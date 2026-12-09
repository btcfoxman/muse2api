"""Select direct/proxy by real layer transfer; import an immutable verified image.

Downloads unchanged registry layers using bounded range requests. Never builds
or installs dependencies; Docker daemon proxy settings are left untouched.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ACCEPT=', '.join(('application/vnd.oci.image.index.v1+json','application/vnd.oci.image.manifest.v1+json',
    'application/vnd.docker.distribution.manifest.list.v2+json','application/vnd.docker.distribution.manifest.v2+json'))

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

class ArtifactHTTPError(RuntimeError):
    def __init__(self,status):
        self.status=int(status)
        super().__init__('registry_http_rejected:status='+str(self.status))

def command(args,env=None,timeout=30,stage='docker_operation'):
    if not re.fullmatch(r'[a-z_]{1,48}',stage):raise ValueError('invalid operation stage')
    try:result=subprocess.run(args,env=env,capture_output=True,timeout=timeout)
    except subprocess.TimeoutExpired:raise RuntimeError('verified_image_timeout:'+stage)from None
    except OSError:raise RuntimeError('verified_image_unavailable:'+stage)from None
    if result.returncode:raise RuntimeError('verified_image_failed:'+stage+':exit='+str(result.returncode))
    return result.stdout

def transport(proxy):
    return urllib.request.build_opener(urllib.request.ProxyHandler({'http':proxy,'https':proxy}if proxy else{}),NoRedirect())

def response(url,proxy,headers=None,timeout=10):
    headers=dict(headers or{})
    client=transport(proxy)
    for _ in range(5):
        parsed=urllib.parse.urlsplit(url)
        if (parsed.scheme!='https' or parsed.username or parsed.password or parsed.port not in(None,443)
            or not(parsed.hostname in{'ghcr.io','github.com'}or str(parsed.hostname).endswith('.githubusercontent.com'))):
            raise RuntimeError('unexpected_artifact_redirect')
        try:return client.open(urllib.request.Request(url,headers=headers),timeout=timeout)
        except urllib.error.HTTPError as error:
            if error.code not in{301,302,303,307,308}:
                status=error.code;error.close();raise ArtifactHTTPError(status)from None
            target=urllib.parse.urljoin(url,error.headers.get('Location',''));error.close()
            if urllib.parse.urlsplit(target).hostname!=parsed.hostname:headers.pop('Authorization',None)
            url=target
    raise RuntimeError('artifact_redirect_budget_exhausted')

def read_bounded(url,proxy,headers=None,limit=2097152):
    with response(url,proxy,headers)as stream:
        value=stream.read(limit+1)
    if len(value)>limit:raise RuntimeError('registry_metadata_too_large')
    return value

def configured_proxy():
    raw=command(['docker','info','--format','{{json .HTTPSProxy}}'],stage='docker_proxy_info').decode().strip()
    proxy=json.loads(raw)if raw else''
    if not proxy:
        raw=command(['docker','info','--format','{{json .HTTPProxy}}'],stage='docker_proxy_info').decode().strip()
        proxy=json.loads(raw)if raw else''
    if not proxy:return''
    parsed=urllib.parse.urlsplit(proxy)
    if parsed.scheme not in{'http','https'}or not parsed.hostname or not parsed.port:raise RuntimeError('deployment_proxy_invalid')
    return proxy

def basic_auth():
    path=Path(os.environ.get('DOCKER_CONFIG')or str(Path.home()/'.docker'))/'config.json'
    config=json.loads(path.read_text())
    for host in('ghcr.io','https://ghcr.io','https://ghcr.io/v1/'):
        value=(config.get('auths',{}).get(host)or{}).get('auth')
        if isinstance(value,str)and re.fullmatch(r'[A-Za-z0-9+/]+={0,2}',value):return value
    raise RuntimeError('isolated_registry_login_required')

def sample(url,proxy,headers,layer_size):
    size=min(8*1048576,layer_size);offset=min(16*1048576,layer_size-size)
    start=time.monotonic();got=0;failure=None;headers_at=None
    class SampleDeadline(TimeoutError):pass
    def expired(*_):raise SampleDeadline()
    previous=signal.signal(signal.SIGALRM,expired)
    signal.setitimer(signal.ITIMER_REAL,12)
    try:
        with response(url,proxy,{**headers,'Range':f'bytes={offset}-{offset+size-1}','Accept-Encoding':'identity'},timeout=8)as stream:
            headers_at=time.monotonic()
            validate_range_response(stream,offset,offset+size-1,layer_size)
            while got<size:
                chunk=stream.read(min(65536,size-got))
                if not chunk:break
                got+=len(chunk)
            if got!=size:failure='short_read'
    except SampleDeadline:failure='deadline'
    except ArtifactHTTPError as error:failure='http_status_'+str(error.status)
    except Exception as error:failure='exception_'+type(error).__name__
    finally:signal.setitimer(signal.ITIMER_REAL,0);signal.signal(signal.SIGALRM,previous)
    finished=time.monotonic();seconds=finished-start
    body_seconds=max(0,finished-headers_at)if headers_at is not None else 0
    return{'route':'proxy'if proxy else'direct','complete':failure is None and got==size,
        'failure_kind':failure,'bytes':got,'seconds':round(seconds,3),
        'ttfb_seconds':round(headers_at-start,3)if headers_at is not None else None,
        'body_seconds':round(body_seconds,3),'bytes_per_second':round(got/max(seconds,.001),2)}

RANGE_BYTES=2*1048576
RANGE_WORKERS=4
RANGE_SECONDS=35
ROUTE_ATTEMPTS=2
TRANSFER_SECONDS=600


def validate_range_response(stream,start,end,total):
    if stream.headers.get('Content-Encoding','identity')not in{'','identity'}:
        raise RuntimeError('layer_unexpected_content_encoding')
    if stream.status==206:
        if stream.headers.get('Content-Range')!=f'bytes {start}-{end}/{total}':
            raise RuntimeError('layer_content_range_mismatch')
    elif stream.status!=200 or start!=0 or end!=total-1:
        raise RuntimeError('layer_range_not_honored')
    length=stream.headers.get('Content-Length')
    if length is not None and length!=str(end-start+1):
        raise RuntimeError('layer_content_length_mismatch')


def read_range(url,proxy,headers,start,end,total,deadline):
    started=time.monotonic();deadline=min(deadline,started+RANGE_SECONDS)
    value=bytearray();expected=end-start+1
    with response(url,proxy,{**headers,'Range':f'bytes={start}-{end}',
                            'Accept-Encoding':'identity'},timeout=8)as stream:
        validate_range_response(stream,start,end,total)
        while len(value)<=expected:
            now=time.monotonic()
            if now>=deadline:raise RuntimeError('layer_range_deadline')
            if now-started>=12 and len(value)/(now-started)<131072:
                raise RuntimeError('layer_range_too_slow')
            chunk=stream.read(min(65536,expected+1-len(value)))
            if not chunk:break
            value.extend(chunk)
    if len(value)!=expected:raise RuntimeError('layer_range_length_mismatch')
    return value


def download_layer(url,descriptor,path,routes,headers,deadline):
    """Write completed ranges in place with at most two attempts per route."""
    size=descriptor['size'];lock=threading.Lock();stop=threading.Event()
    preferred=list(routes);route_bytes={};failures=[]
    with path.open('w+b')as target:
        target.truncate(size)
        def transfer(start):
            end=min(start+RANGE_BYTES,size)-1
            with lock:choices=list(preferred)
            for route in choices*ROUTE_ATTEMPTS:
                if stop.is_set()or time.monotonic()>=deadline:
                    raise RuntimeError('image_download_budget_exhausted')
                label='proxy'if route else'direct'
                try:value=read_range(url,route,headers,start,end,size,deadline)
                except Exception as error:
                    # Exception text may contain a signed URL or credentials.
                    reason=str(error)if type(error)is RuntimeError and re.fullmatch(r'layer_[a-z_]+',str(error))else type(error).__name__
                    with lock:
                        failures.append({'route':label,'reason':reason})
                        if preferred[0]==route:preferred.append(preferred.pop(0))
                    print(json.dumps({'stage':'layer_range_retry','route':label,'reason':reason,
                                      'offset':start}),flush=True)
                    continue
                with lock:
                    target.seek(start);target.write(value)
                    route_bytes[label]=route_bytes.get(label,0)+len(value)
                return len(value)
            stop.set()
            raise RuntimeError('all_bounded_layer_routes_failed')
        with ThreadPoolExecutor(max_workers=RANGE_WORKERS)as pool:
            futures=[pool.submit(transfer,start)for start in range(0,size,RANGE_BYTES)]
            completed=0;last=time.monotonic()
            try:
                for future in as_completed(futures):
                    completed+=future.result()
                    if time.monotonic()-last>=15:
                        print(json.dumps({'stage':'layer_transfer_progress','bytes':completed,'total':size}),flush=True)
                        last=time.monotonic()
            except Exception:
                stop.set()
                for future in futures:future.cancel()
                raise
        target.flush();target.seek(0);digest=hashlib.sha256()
        while chunk:=target.read(1048576):digest.update(chunk)
    if 'sha256:'+digest.hexdigest()!=descriptor['digest']:raise RuntimeError('downloaded_layer_digest_mismatch')
    return {'route_bytes':route_bytes,'range_retries':len(failures)}


def download_archive(folder,archive,repository,manifest,config_raw,temporary_tag,routes,headers):
    """Package downloaded, unchanged blobs for docker load; no image build occurs."""
    deadline=time.monotonic()+TRANSFER_SECONDS;paths={};route_bytes={};retries=0
    for descriptor in manifest['layers']:
        name=descriptor['digest'].split(':')[1]+'.tar.gz'
        if name in paths:continue
        path=folder/name
        proof=download_layer('https://ghcr.io/v2/'+repository+'/blobs/'+descriptor['digest'],
                             descriptor,path,routes,headers,deadline)
        paths[name]=path;retries+=proof['range_retries']
        for route,count in proof['route_bytes'].items():route_bytes[route]=route_bytes.get(route,0)+count
    config_name=manifest['config']['digest'].split(':')[1]+'.json'
    record={'Config':config_name,'RepoTags':[temporary_tag],
            'Layers':[row['digest'].split(':')[1]+'.tar.gz'for row in manifest['layers']]}
    with tarfile.open(archive,mode='w')as bundle:
        for name,value in ((config_name,config_raw),('manifest.json',json.dumps([record]).encode())):
            entry=tarfile.TarInfo(name);entry.size=len(value);bundle.addfile(entry,io.BytesIO(value))
        for name,path in paths.items():bundle.add(path,arcname=name,recursive=False)
    return {'route_bytes':route_bytes,'range_retries':retries}

def check_disk_budget(root,compressed,image_size):
    docker_root=Path(command(['docker','info','--format','{{.DockerRootDir}}'],stage='docker_storage_info').decode().strip())
    if not docker_root.is_absolute() or not docker_root.is_dir():raise RuntimeError('docker_storage_location_unavailable')
    if not isinstance(image_size,int) or image_size<=0:raise RuntimeError('image_size_required')
    # The archive stays compressed, while Docker may stage and unpack layers.
    archive_budget=compressed*2+64*1024*1024
    docker_budget=image_size*2+512*1024*1024
    if root.stat().st_dev==docker_root.stat().st_dev:
        sufficient=shutil.disk_usage(root).free>=archive_budget+docker_budget
    else:
        sufficient=(shutil.disk_usage(root).free>=archive_budget and
                    shutil.disk_usage(docker_root).free>=docker_budget)
    if not sufficient:raise RuntimeError('image_import_disk_budget_unavailable')

MAX_EXPANDED_BYTES=16*1024*1024*1024
MAX_VALIDATION_SECONDS=180
GZIP_LAYERS={'application/vnd.oci.image.layer.v1.tar+gzip',
    'application/vnd.docker.image.rootfs.diff.tar.gzip'}
RAW_LAYERS={'application/vnd.oci.image.layer.v1.tar',
    'application/vnd.docker.image.rootfs.diff.tar'}

def validate_config(raw,descriptor,revision):
    if ('sha256:'+hashlib.sha256(raw).hexdigest()!=descriptor['digest']
            or len(raw)!=descriptor['size']):raise RuntimeError('registry_config_digest_mismatch')
    config=json.loads(raw)
    if config.get('os')!='linux'or config.get('architecture')!='amd64':raise RuntimeError('image_config_platform_mismatch')
    runtime=config.get('config')
    if not isinstance(runtime,dict):raise RuntimeError('image_config_invalid')
    if (runtime.get('Labels')or{}).get('org.opencontainers.image.revision')!=revision:
        raise RuntimeError('image_config_revision_mismatch')
    rootfs=config.get('rootfs')or{}
    if rootfs.get('type')!='layers'or not isinstance(rootfs.get('diff_ids'),list):raise RuntimeError('image_rootfs_invalid')
    if not all(re.fullmatch(r'sha256:[a-f0-9]{64}',str(value))for value in rootfs['diff_ids']):
        raise RuntimeError('image_rootfs_digest_invalid')
    return config

def validate_archive(archive,manifest,config_raw,config,temporary_tag):
    """Verify compressed digests and uncompressed diff_ids without extracting files."""
    started=time.monotonic();expanded=0
    layers=manifest['layers'];diff_ids=config['rootfs']['diff_ids']
    if not 0<len(layers)<=256 or len(layers)!=len(diff_ids):raise RuntimeError('image_layer_count_mismatch')
    compressed=sum(row['size']for row in layers)
    if archive.stat().st_size>compressed+64*1024*1024:raise RuntimeError('image_archive_size_budget_exhausted')
    def budget():
        if time.monotonic()-started>MAX_VALIDATION_SECONDS:raise RuntimeError('image_archive_validation_timeout')
    class HashedReader:
        def __init__(self,stream):self.stream=stream;self.digest=hashlib.sha256();self.count=0
        def read(self,size=-1):
            budget();value=self.stream.read(size);self.digest.update(value);self.count+=len(value);return value
    def member_bytes(bundle,entry,limit):
        if entry.size>limit:raise RuntimeError('image_archive_metadata_too_large')
        stream=bundle.extractfile(entry)
        with stream:return stream.read(limit+1)
    with tarfile.open(archive,mode='r:')as bundle:
        members={}
        for entry in bundle:
            budget();path=PurePosixPath(entry.name)
            if (len(members)>=len(layers)+2 or entry.name in members or not entry.isfile()or entry.size<0
                or '\\'in entry.name or path.is_absolute()or '..'in path.parts or str(path)!=entry.name):
                raise RuntimeError('image_archive_member_invalid')
            members[entry.name]=entry
        if 'manifest.json'not in members:raise RuntimeError('image_archive_manifest_missing')
        records=json.loads(member_bytes(bundle,members['manifest.json'],2097152))
        if not isinstance(records,list)or len(records)!=1:raise RuntimeError('image_archive_manifest_invalid')
        record=records[0]
        if record.get('RepoTags')!=[temporary_tag]:raise RuntimeError('image_archive_tags_mismatch')
        names=record.get('Layers')
        if not isinstance(names,list)or len(names)!=len(layers):raise RuntimeError('image_archive_layers_mismatch')
        config_name=record.get('Config')
        if not isinstance(config_name,str)or config_name not in members or not all(isinstance(name,str)and name in members for name in names):
            raise RuntimeError('image_archive_member_reference_invalid')
        required=set(names)|{'manifest.json',config_name}
        if set(members)!=required:raise RuntimeError('image_archive_members_mismatch')
        if member_bytes(bundle,members[config_name],2097152)!=config_raw:
            raise RuntimeError('image_archive_config_mismatch')
        for descriptor,name,diff_id in zip(layers,names,diff_ids):
            entry=members[name]
            if entry.size!=descriptor['size']:raise RuntimeError('image_archive_layer_size_mismatch')
            raw=HashedReader(bundle.extractfile(entry));digest=hashlib.sha256()
            media=descriptor.get('mediaType')
            if media in GZIP_LAYERS:stream=gzip.GzipFile(fileobj=raw,mode='rb')
            elif media in RAW_LAYERS:stream=raw
            else:raise RuntimeError('image_archive_compression_unsupported')
            try:
                while True:
                    chunk=stream.read(1048576)
                    if not chunk:break
                    expanded+=len(chunk);digest.update(chunk);budget()
                    if expanded>MAX_EXPANDED_BYTES:raise RuntimeError('image_archive_expansion_budget_exhausted')
                while raw.read(1048576):pass
            finally:
                if stream is not raw:stream.close()
                raw.stream.close()
            if raw.count!=descriptor['size']or'sha256:'+raw.digest.hexdigest()!=descriptor['digest']:
                raise RuntimeError('image_archive_compressed_digest_mismatch')
            if 'sha256:'+digest.hexdigest()!=diff_id:raise RuntimeError('image_archive_rootfs_digest_mismatch')
    return {'verified_layer_count':len(layers),'verified_expanded_bytes':expanded,
        'verified_compressed_layer_bytes':compressed}

CONFIG_DEFAULTS={'Hostname':'','Domainname':'','User':'','AttachStdin':False,'AttachStdout':False,
    'AttachStderr':False,'Tty':False,'OpenStdin':False,'StdinOnce':False,'NetworkDisabled':False,
    'ArgsEscaped':False,'Env':[],'Cmd':[],'Entrypoint':[],'OnBuild':[],'Shell':[],
    'Volumes':{},'ExposedPorts':{},'Labels':{},'WorkingDir':'','Image':'','MacAddress':'',
    'StopSignal':'','StopTimeout':0,'Healthcheck':None}

def semantic_config(values):
    result={}
    for key,value in values.items():
        default=CONFIG_DEFAULTS.get(key)
        if key in CONFIG_DEFAULTS and value is None:value=default
        if key=='Healthcheck'and isinstance(value,dict):
            health_defaults={'Test':[],'Interval':0,'Timeout':0,'StartPeriod':0,'StartInterval':0,'Retries':0}
            value={name:(health_defaults[name]if item is None and name in health_defaults else item)for name,item in value.items()}
            value={name:item for name,item in value.items()if name not in health_defaults or item!=health_defaults[name]}
            value=value or None
        if key not in CONFIG_DEFAULTS or value!=default:result[key]=value
    return result

def verify_loaded_image(info,config,revision):
    actual_id=info.get('Id','')
    if not re.fullmatch(r'sha256:[a-f0-9]{64}',actual_id):raise RuntimeError('loaded_image_id_invalid')
    expected=semantic_config(config['config']);actual=semantic_config(info.get('Config')or{})
    if actual!=expected:
        raise RuntimeError('loaded_image_config_mismatch')
    if (info.get('Config',{}).get('Labels')or{}).get('org.opencontainers.image.revision')!=revision:
        raise RuntimeError('loaded_image_revision_mismatch')
    if info.get('Os')!=config['os']or info.get('Architecture')!=config['architecture']:
        raise RuntimeError('loaded_image_platform_mismatch')
    rootfs=info.get('RootFS')or{}
    if rootfs.get('Type')!=config['rootfs']['type']or rootfs.get('Layers')!=config['rootfs']['diff_ids']:
        raise RuntimeError('loaded_image_rootfs_mismatch')
    for source,target in(('variant','Variant'),('os.version','OsVersion'),('os.features','OsFeatures')):
        if source in config and config[source]!=info.get(target):raise RuntimeError('loaded_image_platform_metadata_mismatch')
    if type(info.get('Size'))is not int or info['Size']<=0:raise RuntimeError('loaded_image_size_invalid')
    return actual_id

def cached_layer_prefix(config):
    """Only reuse the running service's matching, ordered content-addressed layers."""
    try:
        image_id=command(['docker','inspect','--format','{{.Image}}','muse2api'],
                         stage='docker_current_image').decode().strip()
        if not re.fullmatch(r'sha256:[a-f0-9]{64}',image_id):return 0
        info=json.loads(command(['docker','image','inspect',image_id],stage='docker_cached_layers'))[0]
        if info.get('Os')!=config['os']or info.get('Architecture')!=config['architecture']:return 0
        actual=(info.get('RootFS')or{}).get('Layers',[]);count=0
        for expected,available in zip(config['rootfs']['diff_ids'],actual):
            if expected!=available:break
            count+=1
        return count
    except (RuntimeError,ValueError,KeyError,IndexError,TypeError):return 0

def pull_cached_image(reference,image,manifest,config,revision):
    """Docker verifies registry blobs and reuses its local content-addressed cache."""
    command(['docker','pull','--platform','linux/amd64',reference],timeout=90,
            stage='docker_pull_cached_layers')
    info=json.loads(command(['docker','image','inspect',reference],stage='docker_inspect_pulled_digest'))[0]
    actual_id=verify_loaded_image(info,config,revision)
    # Classic Docker identifies an image by its config; the containerd image store
    # can report the manifest digest instead. Both must be bound to this verified pull.
    if actual_id not in{manifest['config']['digest'],reference.rsplit('@',1)[1]}:
        raise RuntimeError('pulled_image_digest_mismatch')
    if reference not in(info.get('RepoDigests')or[]):raise RuntimeError('pulled_manifest_digest_missing')
    command(['docker','tag',actual_id,image],stage='docker_tag_verified_revision')
    return info

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--image',required=True);parser.add_argument('--digest',required=True)
    parser.add_argument('--image-size',required=True,type=int)
    parser.add_argument('--deploy-path',required=True);args=parser.parse_args()
    if not re.fullmatch(r'ghcr\.io/btcfoxman/muse2api:[a-f0-9]{40}',args.image):raise RuntimeError('unexpected_image_reference')
    if not re.fullmatch(r'sha256:[a-f0-9]{64}',args.digest):raise RuntimeError('expected_manifest_digest_required')
    root=Path(args.deploy_path).resolve()
    if root!=Path('/home/btcfoxman/docker/muse2api'):raise RuntimeError('unexpected_deployment_directory')
    root.joinpath('.pull-tools').mkdir(exist_ok=True,mode=0o700)
    proxy=configured_proxy();routes=[None,proxy]if proxy else[None]
    repository=args.image[len('ghcr.io/'):].rsplit(':',1)[0]
    authorization=None;metadata_route=None;metadata_ok=False
    token_url='https://ghcr.io/token?'+urllib.parse.urlencode({'service':'ghcr.io','scope':'repository:'+repository+':pull'})
    for route in routes:
        try:
            token=json.loads(read_bounded(token_url,route,{'Authorization':'Basic '+basic_auth()}))['token']
            authorization={'Authorization':'Bearer '+token,'Accept':ACCEPT}
            raw=read_bounded('https://ghcr.io/v2/'+repository+'/manifests/'+args.digest,route,authorization)
            if 'sha256:'+hashlib.sha256(raw).hexdigest()!=args.digest:raise RuntimeError('registry_manifest_digest_mismatch')
            metadata_route=route;metadata_ok=True;break
        except Exception:continue
    if not metadata_ok:raise RuntimeError('registry_manifest_unavailable')
    manifest=json.loads(raw);image_digest=args.digest
    if 'manifests'in manifest:
        candidates=[row for row in manifest['manifests']if row.get('platform',{}).get('os')=='linux'and row.get('platform',{}).get('architecture')=='amd64']
        if len(candidates)!=1:raise RuntimeError('image_platform_not_unique')
        image_digest=candidates[0]['digest']
        raw=read_bounded('https://ghcr.io/v2/'+repository+'/manifests/'+image_digest,metadata_route,authorization)
        if 'sha256:'+hashlib.sha256(raw).hexdigest()!=image_digest:raise RuntimeError('image_manifest_digest_mismatch')
        manifest=json.loads(raw)
    config_digest=manifest['config']['digest']
    if not re.fullmatch(r'sha256:[a-f0-9]{64}',config_digest):raise RuntimeError('invalid_image_config')
    if type(manifest['config'].get('size'))is not int or not 0<manifest['config']['size']<=2097152:
        raise RuntimeError('invalid_image_config_size')
    if not all(re.fullmatch(r'sha256:[a-f0-9]{64}',str(row.get('digest',''))) for row in manifest['layers']):
        raise RuntimeError('invalid_layer_digest')
    if not all(type(row.get('size'))is int and row['size']>0 for row in manifest['layers']):
        raise RuntimeError('invalid_layer_size')
    revision=args.image.rsplit(':',1)[1]
    config_raw=None
    for route in dict.fromkeys([metadata_route,*routes]):
        try:
            candidate=read_bounded('https://ghcr.io/v2/'+repository+'/blobs/'+config_digest,route,authorization)
            config=validate_config(candidate,manifest['config'],revision)
            config_raw=candidate;break
        except Exception:continue
    if config_raw is None:raise RuntimeError('registry_verified_config_unavailable')
    if not 0<len(manifest['layers'])<=256 or len(manifest['layers'])!=len(config['rootfs']['diff_ids']):
        raise RuntimeError('image_layer_count_mismatch')
    cached=cached_layer_prefix(config)
    pending=manifest['layers'][cached:]
    remaining=sum(row['size']for row in pending)
    use_cache=cached>0 and remaining<=16*1048576
    layers=(pending or [manifest['config']])if use_cache else manifest['layers']
    if not layers:raise RuntimeError('image_transfer_sample_unavailable')
    layer=max(layers,key=lambda row:row['size'])
    samples=[sample('https://ghcr.io/v2/'+repository+'/blobs/'+layer['digest'],route,authorization,layer['size'])for route in routes]
    print(json.dumps({'stage':'image_transfer_samples','route_samples':samples}),flush=True)
    ordered=sorted(zip(routes,samples),key=lambda pair:(pair[1]['complete'],pair[1]['bytes_per_second']),reverse=True)
    if not any(item['complete']for _,item in ordered):
        raise RuntimeError('image_transfer_routes_unavailable')
    compressed=sum(row['size']for row in manifest['layers'])
    check_disk_budget(root,compressed,args.image_size)
    daemon_sample=next(item for route,item in ordered if route==proxy or (not proxy and route is None))
    best=ordered[0][1]
    # The daemon uses its existing configured route. Compare total transfer time:
    # a cached pull can fetch kilobytes where the archive fallback needs hundreds of MB.
    if (use_cache and daemon_sample['complete'] and
            remaining/max(daemon_sample['bytes_per_second'],1)<compressed/max(best['bytes_per_second'],1)):
        reference='ghcr.io/'+repository+'@'+image_digest
        print(json.dumps({'stage':'cached_image_pull','cached_layer_prefix':cached,
                          'remaining_compressed_bytes':remaining,'route':'proxy'if proxy else'direct'}),flush=True)
        try:
            info=pull_cached_image(reference,args.image,manifest,config,revision)
        except Exception as error:
            reason=str(error)if type(error)is RuntimeError and re.fullmatch(r'[a-z_]+(?::[a-z_0-9=]+)*',str(error))else type(error).__name__
            print(json.dumps({'stage':'cached_image_pull_failed','reason':reason}),flush=True)
        else:
            receipt={'image':args.image,'manifest_digest':args.digest,'platform_manifest_digest':image_digest,
                     'loaded_config_digest':config_digest,'loaded_image_id':info['Id'],
                     'selected_route':'proxy'if proxy else'direct','route_samples':samples,
                     'transfer_method':'docker_verified_digest_with_layer_cache','cached_layer_prefix':cached,
                     'remaining_compressed_bytes':remaining,'verified_layer_count':len(manifest['layers']),
                     'docker_daemon_proxy_changed':False,'builds_or_dependency_installs':0}
            (root/'last-image-pull.safe.json').write_text(json.dumps(receipt,indent=2)+'\n')
            print(json.dumps(receipt),flush=True)
            return
    with tempfile.TemporaryDirectory(prefix='verified-pull-',dir=root/'.pull-tools')as temporary:
        folder=Path(temporary);archive=folder/'image.tar'
        temporary_tag='ghcr.io/'+repository+':i-was-a-digest'
        transfer_proof=download_archive(folder,archive,repository,manifest,config_raw,temporary_tag,
                                        [route for route,_ in ordered],authorization)
        selected=next(iter(transfer_proof['route_bytes']))if len(transfer_proof['route_bytes'])==1 else'mixed'
        try:archive_proof=validate_archive(archive,manifest,config_raw,config,temporary_tag)
        except RuntimeError:raise
        except (OSError,ValueError,TypeError,KeyError,tarfile.TarError):
            raise RuntimeError('image_archive_validation_failed')from None
        # Docker stores differ in their reported Size. Budget with the measured,
        # cryptographically checked uncompressed layer bytes before importing.
        check_disk_budget(root,compressed,archive_proof['verified_expanded_bytes'])
        command(['docker','load','-i',str(archive)],timeout=240,stage='docker_load_verified_archive')
        loaded=command(['docker','image','inspect',temporary_tag],stage='docker_inspect_loaded_tag')
        try:
            info=json.loads(loaded)[0]
            actual_id=verify_loaded_image(info,config,revision)
        except RuntimeError:raise
        except (ValueError,TypeError,KeyError,IndexError,AttributeError):
            raise RuntimeError('docker_loaded_metadata_invalid')from None
        command(['docker','tag',actual_id,args.image],stage='docker_tag_verified_revision')
    receipt={'image':args.image,'manifest_digest':args.digest,'platform_manifest_digest':image_digest,
        'loaded_config_digest':config_digest,'loaded_image_id':actual_id,'selected_route':selected,'route_samples':samples,
        'cloud_reported_image_size':args.image_size,'loaded_reported_image_size':info['Size'],
        'store_size_reporting_difference':info['Size']-args.image_size,'archive_proof':archive_proof,
        'transfer_method':'verified_registry_ranges','transfer_proof':transfer_proof,
        'docker_daemon_proxy_changed':False,'builds_or_dependency_installs':0}
    (root/'last-image-pull.safe.json').write_text(json.dumps(receipt,indent=2)+'\n')
    print(json.dumps(receipt))

if __name__=='__main__':
    try:main()
    except Exception as error:raise SystemExit('Verified image pull failed: '+str(error)if isinstance(error,RuntimeError)else'Verified image pull failed (details redacted)')
