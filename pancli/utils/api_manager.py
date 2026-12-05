

from . import api, rsa_utils, auth_session, local_storage

import time, os, re, json, hashlib, threading
import requests
from concurrent.futures import ThreadPoolExecutor


MiB = 1024 * 1024
DEFAULT_PART_SIZE = 16 * MiB
MIN_PART_SIZE = 5 * MiB        # S3 limit (except the last part)
MAX_PARTS = 10000              # S3 limit
PART_RETRY = 10
AUTH_BATCH = 8                 # number of part urls requested at a time
DOWNLOAD_CHUNK = MiB
DOWNLOAD_RETRY = 10            # consecutive failures without progress before giving up
PART_SUFFIX = '.bhpan-part'


def adjust_part_size(file_size: int, part_size: int) -> int:
    part_size = max(int(part_size), MIN_PART_SIZE)
    while ((file_size + part_size - 1) // part_size > MAX_PARTS):
        part_size *= 2
    return part_size


class UploadStateStore():
    '''
    stores multipart upload progress on disk so an interrupted upload can be resumed.
    one json file per (local file, size, mtime, remote dir, name).
    '''

    def __init__(self, folder='bhpan/uploads'):
        self.dir = os.path.join(local_storage.get_user_data_dir(), folder)
        os.makedirs(self.dir, exist_ok=True)

    def make_key(self, local_path, parent_dir_id, name):
        st = os.stat(local_path)
        raw = '\n'.join([os.path.abspath(local_path), str(st.st_size), str(int(st.st_mtime)), parent_dir_id, name])
        return hashlib.sha1(raw.encode('utf-8')).hexdigest()

    def _path(self, key):
        return os.path.join(self.dir, key + '.json')

    def load(self, key):
        try:
            with open(self._path(key), 'r') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def save(self, key, state):
        tmp = self._path(key) + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(state, f)
        os.replace(tmp, self._path(key))

    def remove(self, key):
        try:
            os.remove(self._path(key))
        except OSError:
            pass


class ApiManagerException(Exception):
    pass

class UploadException(ApiManagerException):
    pass

class DownloadException(ApiManagerException):
    pass

class WrongPasswordException(ApiManagerException):
    pass

class InvalidRootException(ApiManagerException):
    pass

class NeedReviewException(ApiManagerException):
    pass

class MoveToChildDirectoryException(ApiManagerException):
    pass

class FileMetaData():

    size: int=0
    docid: str=None 
    rev: str=None           # 文件版本ID
    modified: int=0         # 文件版本上传时间，UTC时间，此为上传版本时的服务器时间
    client_mtime: int=0     # 由客户端设置的文件本地修改时间
    name: str=None          # 文件版本上传时文件名称
    editor: str=None        # 文件版本上传编辑者名称
    site: str=None
    tags: list=None

    def __str__(self) -> str:
        res = ''
        for k in ['size', 'docid', 'rev', 'modified', 'client_mtime', 'name', 'editor', 'site', 'tags']:
            res += f'{k}: {getattr(self, k)}\n'
        return res[:-1]


class ResourceInfoData():

    size: int=0
    docid: str=None
    name: str=None
    rev: str=None           # 文件版本ID
    client_mtime: int=0     # 由客户端设置的文件本地修改时间
    modified: int=0         # 文件版本上传时间，UTC时间，此为上传版本时的服务器时间

    def __str__(self) -> str:
        res = ''
        for k in ['size', 'docid', 'rev', 'modified', 'client_mtime', 'name']:
            res += f'{k}: {getattr(self, k)}\n'
        return res[:-1]


class LinkInfoData():

    link: str = None
    password: str = None
    perm: int = None
    endtime: int = None
    limittimes: int = None
    
    def __str__(self) -> str:
        res = ''
        for k in ['link', 'password', 'perm', 'endtime', 'limittimes']:
            res += f'{k}: {getattr(self, k)}\n'
        return res[:-1]



class ApiManager():

    _tokenid = ''
    _expires = 0

    def __init__(self, host, username, password, pubkey, encrypted=None, cached_token=None, cached_expire=None):
        self.base_url = f'https://{host}:443/api/efast/v1'
        self.host = host
        self._pubkey = pubkey
        self._password = password
        self._username = username
        self._encrypted = encrypted
        assert (password is not None and pubkey is not None) or encrypted is not None
        
        # print(cached_expire)
        if (cached_token is not None and cached_expire is not None):
            self._tokenid = cached_token
            self._expires = cached_expire
            self._check_token(use_request=True)
        else:
            self._check_token()
    
    def _update_token(self):
        # print('update')
        encrypted = self._encrypted
        if (encrypted is None):
            encrypted = rsa_utils.encrypt(self._password, self._pubkey)
            self._encrypted = encrypted
        try:
            access_token = auth_session.get_access_token(f'https://{self.host}:443/', self._username, self._encrypted, verbose=False)
        except api.ApiException as e:
            if (e.err is not None and e.err['code'] == 401001003):
                raise WrongPasswordException(e)
            else:
                raise
        # self._tokenid = r['tokenid']
        # self._userid = r['userid']
        self._expires = 3600 + time.time()
        self._tokenid = access_token

    def _check_token(self, use_request=False):
        if (use_request):
            if (time.time() > (self._expires - 60)):
                self._update_token()
            else:
                try:
                    self.get_entrydoc()
                except api.ApiException as e:
                    if (e.err is not None and e.err['code'] == 401001001): # invalid token
                        print('updating token cache')
                        self._update_token()
        else:
            if (time.time() > (self._expires - 60)):
                self._update_token()

    # dir/file
    def get_resource_id(self, path: str):
        '''returns None if path does not exist'''
        info = self.get_resource_info_by_path(path)
        if (info is None):
            return None
        return info.docid
    
    def get_resource_info_by_path(self, path: str):
        '''returns None if path does not exist'''
        self._check_token()
        if (path is None or path == ''):
            return None
        try:
            # print(path)
            r = api.post_json(self._make_url('/file/getinfobypath'), {
                'namepath': path,
            }, tokenid=self._tokenid)
        except api.ApiException as e:
            if (e.err is not None and (e.err['code'] in [404006, 403024, 404002006])):
                return None
            else:
                raise
        res = ResourceInfoData()
        for k in ['size', 'docid', 'rev', 'modified', 'client_mtime', 'name']:
            setattr(res, k, r[k])
        return res

    def list_root(self):
        '''
        entry-doc-lib?sort=doc_lib_name&direction=asc
        [
            {
                "attr": 83886164,
                "created_at": "2021-10-27T14:28:50Z",
                "created_by": {
                    "id": "33e88d54-3732-11ec-931c-a0369f2112f0",
                    "name": "0_MAC版M1芯片安装包及说明",
                    "type": ""
                },
                "id": "gns:\/\/7E2DB21C35B943D9BC9E043AEFCCC128",
                "modified_at": "2023-05-09T02:08:33Z",
                "modified_by": {
                    "id": "33e88d54-3732-11ec-931c-a0369f2112f0",
                    "name": "0_MAC版M1芯片安装包及说明",
                    "type": "user"
                },
                "name": "0_MAC版M1芯片安装包及说明",
                "rev": "45D3C67743CA434FB409B77FEA0F644A",
                "type": "shared_user_doc_lib"
            }, ...
        ]
        '''
        r = api.get_url(self._make_url('/entry-doc-lib?sort=doc_lib_name&direction=asc'), tokenid=self._tokenid)
        return r

    def get_resource_path(self, docid: str):
        self._check_token()
        r = api.post_json(self._make_url('/file/convertpath'), {
            'docid': docid
        }, tokenid=self._tokenid)
        return r['namepath']

    def get_entrydoc(self):
        self._check_token()
        r = api.get_url(self._make_url('/entry-doc-lib?type=user_doc_lib&sort=doc_lib_name&direction=asc'), tokenid=self._tokenid)
        return r 


    def get_entrydoc_legacy(self):
        self._check_token()
        r = api.post_json(self._make_url('/entrydoc2/get'), {
            "doctype": 1,
        }, tokenid=self._tokenid)
        return r['docinfos']

    # unused
    def resource_is_file(self, docid: str):
        self._check_token()
        try:
            meta = self.get_file_meta(docid)
        except api.ApiException as e:
            if (e.err is not None and e.err['errcode'] == 403015):
                return False # is directory
            else:
                raise
        return True

    # file attr
    def set_file_attr(self, file_id: str, attr: list):
        self._check_token()
        r = api.post_json(self._make_url('/file/setfilecustomattribute'), {
            "docid": file_id,
            "attribute": attr,
        }, tokenid=self._tokenid)
    
    def get_file_attr(self, file_id: str):
        self._check_token()
        r = api.post_json(self._make_url('/file/getfilecustomattribute'), {
            'docid': file_id,
        }, tokenid=self._tokenid)
        return r
    
    # file tag
    def add_file_tag(self, file_id: str, tag: str):
        self._check_token()
        r = api.post_json(self._make_url('/file/addtag'), {
            'docid': file_id,
            'tag': tag,
        }, tokenid=self._tokenid)
    
    def add_file_tags(self, file_id: str, tags: list):
        self._check_token()
        r = api.post_json(self._make_url('/file/addtags'), {
            'docid': file_id,
            'tags': tags,
        }, tokenid=self._tokenid)
    
    def delete_file_tag(self, file_id: str, tag: str):
        self._check_token()
        r = api.post_json(self._make_url('/file/deletetag'), {
            'docid': file_id,
            'tag': tag,
        }, tokenid=self._tokenid)

    def get_file_tags(self, file_id: str):
        self._check_token()
        r = api.post_json(self._make_url('/file/attribute'), {
            'docid': file_id,
        }, tokenid=self._tokenid)
        return r['tags']

    # file 
    def get_file_meta(self, file_id: str):
        self._check_token()
        r = api.post_json(self._make_url('/file/metadata'), {
            "docid": file_id,
        }, tokenid=self._tokenid)
        
        res = FileMetaData()
        for k in ['size', 'docid', 'rev', 'modified', 'client_mtime', 'name', 'editor', 'site', 'tags']:
            setattr(res, k, r[k])
        return res

    def delete_file(self, file_id: str):
        self._check_token()
        r = api.post_json(self._make_url('/file/delete'), {
            'docid': file_id,
        }, tokenid=self._tokenid)
    
    def upload_file(self, parent_dir_id: str, name: str, content: bytes, check_existence: bool=True, stream_len=None) -> str:
        '''
            upload small files < 5GB, return docid
            pass content=filestream and stream_len=<len> to enable stream upload mode
        '''
        self._check_token()

        if (check_existence):
            parent_dir = self.get_resource_path(parent_dir_id)
            existing_file_id = self.get_resource_id(parent_dir + '/' + name)
            edit_mode = existing_file_id is not None
        else:
            edit_mode = False

        # start upload
        r = api.post_json(self._make_url('/file/osbeginupload'), {
            'docid': existing_file_id if edit_mode else parent_dir_id,
            'length': stream_len if stream_len is not None else len(content),
            'name': None if edit_mode else name,
            'reqmethod': 'PUT',
        }, tokenid=self._tokenid)
        #print(r)

        # put
        headers = dict()
        for header_str in r['authrequest'][2:]:
            sp = header_str.split(': ')
            if (len(sp) == 2):
                headers[sp[0]] = sp[1]
        r_put = api.put_file(r['authrequest'][1], headers, content)
        if (r_put.status_code not in (200, 201)):
            raise UploadException(f'object storage returned HTTP {r_put.status_code}: {r_put.text[:300]}')

        # finish
        r_finish = api.post_json(self._make_url('/file/osendupload'), {
            'docid': r['docid'],
            'rev': r['rev'],
        }, tokenid=self._tokenid)
        #print(r_finish)
        return r['docid']
    
    # ---------------- large file upload ----------------

    def _find_existing_file(self, parent_dir_id: str, name: str):
        parent_dir = self.get_resource_path(parent_dir_id)
        return self.get_resource_id(parent_dir + '/' + name)

    @staticmethod
    def _parse_authrequest_headers(authrequest: list) -> dict:
        headers = dict()
        for header_str in authrequest[2:]:
            sp = header_str.split(': ', 1)
            if (len(sp) == 2):
                headers[sp[0]] = sp[1]
        return headers

    def _put_with_auth(self, authrequest: list, content: bytes):
        '''PUT one block of bytes to object storage, return ETag (without quotes). raises UploadException.'''
        headers = self._parse_authrequest_headers(authrequest)
        r = api.put_file(authrequest[1], headers, content)
        if (r.status_code not in (200, 201)):
            raise UploadException(f'object storage returned HTTP {r.status_code}: {r.text[:300]}')
        etag = (r.headers.get('ETag') or '').strip('"')
        expected = hashlib.md5(content).hexdigest()
        if (etag and etag.lower() != expected):
            raise UploadException(f'ETag mismatch: server {etag}, local md5 {expected}')
        return etag or expected

    def upload_file_single_put(self, parent_dir_id: str, name: str, content: bytes, existing_file_id: str=None) -> str:
        '''upload bytes with one PUT (retry-safe). returns docid'''
        self._check_token()
        edit_mode = existing_file_id is not None
        r = api.post_json(self._make_url('/file/osbeginupload'), {
            'docid': existing_file_id if edit_mode else parent_dir_id,
            'length': len(content),
            'name': None if edit_mode else name,
            'reqmethod': 'PUT',
        }, tokenid=self._tokenid)
        last_err = None
        for retry in range(PART_RETRY):
            try:
                self._put_with_auth(r['authrequest'], content)
                break
            except UploadException as e:
                last_err = e
                print(f'upload failed ({e}), retry {retry+1}')
                time.sleep(1)
        else:
            raise last_err
        self._check_token()
        api.post_json(self._make_url('/file/osendupload'), {
            'docid': r['docid'],
            'rev': r['rev'],
        }, tokenid=self._tokenid)
        return r['docid']

    def _get_part_auth(self, docid, rev, uploadid, part_numbers):
        '''returns {part_number(int): authrequest}'''
        self._check_token()
        part_numbers = sorted(part_numbers)
        # express as comma separated ranges, e.g. "1-3,5,7-8"
        ranges = []
        start = prev = part_numbers[0]
        for n in part_numbers[1:] + [None]:
            if (n is not None and n == prev + 1):
                prev = n
                continue
            ranges.append(f'{start}-{prev}' if start != prev else f'{start}')
            if (n is not None):
                start = prev = n
        r = api.post_json(self._make_url('/file/osuploadpart'), {
            'docid': docid,
            'rev': rev,
            'uploadid': uploadid,
            'parts': ','.join(ranges),
            'reqmethod': 'PUT',
        }, tokenid=self._tokenid)
        return {int(k): v for k, v in r['authrequests'].items()}

    def _complete_multipart(self, docid, rev, uploadid, partinfo: dict):
        self._check_token()
        r = api.post_raw(self._make_url('/file/oscompleteupload'), {
            'docid': docid,
            'rev': rev,
            'uploadid': uploadid,
            'partinfo': {str(k): v for k, v in partinfo.items()},
        }, tokenid=self._tokenid)
        # response: multipart body with an XML part (CompleteMultipartUpload) and a JSON part (authrequest)
        content_type = r.headers.get('Content-Type', '')
        m = re.search(r'boundary=([^;]+)', content_type)
        if (m is None):
            raise UploadException(f'unexpected oscompleteupload response: {content_type} {r.text[:300]}')
        boundary = m.group(1).strip().strip('"')
        xml_body = None
        authrequest = None
        for seg in r.content.split(b'--' + boundary.encode()):
            seg = seg.strip()
            if (seg in (b'', b'--')):
                continue
            # a segment may carry part headers, the payload starts after the first blank line if so
            if (b'\r\n\r\n' in seg and not seg.startswith((b'<', b'{'))):
                seg = seg.split(b'\r\n\r\n', 1)[1].strip()
            if (seg.startswith(b'<')):
                xml_body = seg
            elif (seg.startswith(b'{')):
                authrequest = json.loads(seg)['authrequest']
        if (xml_body is None or authrequest is None):
            raise UploadException(f'can not parse oscompleteupload response: {r.text[:300]}')
        headers = self._parse_authrequest_headers(authrequest)
        rr = api.request_with_retry(authrequest[0], authrequest[1], headers=headers, data=xml_body)
        if (rr.status_code != 200 or b'<Error>' in rr.content):
            raise UploadException(f'complete multipart failed: HTTP {rr.status_code} {rr.text[:300]}')
        self._check_token()
        api.post_json(self._make_url('/file/osendupload'), {
            'docid': docid,
            'rev': rev,
        }, tokenid=self._tokenid)

    def upload_file_multipart(self, parent_dir_id: str, name: str, local_path: str, *,
            part_size: int=DEFAULT_PART_SIZE, workers: int=1, existing_file_id: str=None,
            progress=None, state_store=None) -> str:
        '''
        upload a local file in parts, returns docid.
        progress: callable(n_bytes) called as data is uploaded
        state_store: UploadStateStore, enables resume after interruption
        '''
        file_size = os.path.getsize(local_path)
        part_size = adjust_part_size(file_size, part_size)
        n_parts = (file_size + part_size - 1) // part_size
        edit_mode = existing_file_id is not None

        state_key = None
        state = None
        if (state_store is not None):
            state_key = state_store.make_key(local_path, parent_dir_id, name)
            state = state_store.load(state_key)
            if (state is not None and state.get('part_size') != part_size):
                state = None

        if (state is not None):
            # check the stored upload is still accepted by the server
            try:
                self._get_part_auth(state['docid'], state['rev'], state['uploadid'], [1])
                print(f'resuming upload, {len(state["parts"])}/{n_parts} parts done')
            except api.ApiException:
                print('stored upload session expired, starting over')
                state_store.remove(state_key)
                state = None

        if (state is None):
            self._check_token()
            r = api.post_json(self._make_url('/file/osinitmultiupload'), {
                'docid': existing_file_id if edit_mode else parent_dir_id,
                'length': file_size,
                'name': None if edit_mode else name,
                'ondup': 3 if edit_mode else 1,
            }, tokenid=self._tokenid)
            state = {
                'docid': r['docid'], 'rev': r['rev'], 'uploadid': r['uploadid'],
                'part_size': part_size, 'parts': {},
            }
            if (state_store is not None):
                state_store.save(state_key, state)

        done = {int(k): v for k, v in state['parts'].items()}
        if (progress is not None):
            progress(sum(v[1] for v in done.values()))
        todo = [n for n in range(1, n_parts + 1) if n not in done]
        lock = threading.Lock()

        def read_part(n):
            with open(local_path, 'rb') as f:
                f.seek((n - 1) * part_size)
                return f.read(part_size)

        def upload_part(n, auth):
            content = read_part(n)
            last_err = None
            for retry in range(PART_RETRY):
                if (auth is None):
                    try:
                        auth = self._get_part_auth(state['docid'], state['rev'], state['uploadid'], [n])[n]
                    except Exception as e:
                        last_err = e
                        print(f'part {n}: getting upload url failed ({e}), retry {retry+1}')
                        time.sleep(2)
                        continue
                try:
                    etag = self._put_with_auth(auth, content)
                except Exception as e:
                    last_err = e
                    print(f'part {n}: {e}, retry {retry+1}')
                    auth = None  # signature may have expired, get a fresh one
                    time.sleep(2)
                    continue
                with lock:
                    done[n] = [etag, len(content)]
                    state['parts'][str(n)] = [etag, len(content)]
                    if (state_store is not None):
                        state_store.save(state_key, state)
                if (progress is not None):
                    progress(len(content))
                return
            raise UploadException(f'part {n} failed after {PART_RETRY} retries: {last_err}')

        # request signed urls in small batches so they do not expire before use
        batch = max(AUTH_BATCH, workers * 2)
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for i in range(0, len(todo), batch):
                nums = todo[i:i + batch]
                auths = self._get_part_auth(state['docid'], state['rev'], state['uploadid'], nums)
                futures = [pool.submit(upload_part, n, auths.get(n)) for n in nums]
                for fu in futures:
                    fu.result()

        self._complete_multipart(state['docid'], state['rev'], state['uploadid'], done)
        if (state_store is not None):
            state_store.remove(state_key)
        return state['docid']

    def upload_local_file(self, parent_dir_id: str, name: str, local_path: str, *,
            part_size: int=DEFAULT_PART_SIZE, workers: int=1, progress=None, state_store=None) -> str:
        '''upload entry for local files: single PUT for small files, multipart for large ones'''
        self._check_token()
        existing_file_id = self._find_existing_file(parent_dir_id, name)
        file_size = os.path.getsize(local_path)
        if (file_size <= part_size):
            with open(local_path, 'rb') as f:
                content = f.read()
            docid = self.upload_file_single_put(parent_dir_id, name, content, existing_file_id)
            if (progress is not None):
                progress(len(content))
            return docid
        return self.upload_file_multipart(parent_dir_id, name, local_path, part_size=part_size,
            workers=workers, existing_file_id=existing_file_id, progress=progress, state_store=state_store)

    def download_to_file(self, file_id: str, dest_path: str, *, progress=None, chunk_size: int=DOWNLOAD_CHUNK) -> int:
        '''
        download a remote file to dest_path with resume support, returns file size.
        data is written to <dest>.bhpan-part first, with <dest>.bhpan-part.json recording docid/rev/size;
        rerunning after an interruption continues from the existing part file if the remote rev is unchanged.
        network errors during transfer are retried from the current offset with a fresh download url.
        '''
        part_path = dest_path + PART_SUFFIX
        meta_path = part_path + '.json'

        def get_auth():
            self._check_token()
            return api.post_json(self._make_url('/file/osdownload'), {
                'docid': file_id,
                'authtype': 'QUERY_STRING',
            }, tokenid=self._tokenid)

        r = get_auth()
        rev, size = r['rev'], r['size']

        offset = 0
        try:
            with open(meta_path, 'r') as f:
                meta = json.load(f)
            if (meta.get('docid') == file_id and meta.get('rev') == rev and meta.get('size') == size
                    and os.path.isfile(part_path)):
                offset = os.path.getsize(part_path)
                if (offset > size):
                    offset = 0
                elif (offset > 0):
                    print(f'resuming download from {offset} bytes')
        except (OSError, ValueError):
            pass
        if (offset == 0):
            open(part_path, 'wb').close()
            with open(meta_path, 'w') as f:
                json.dump({'docid': file_id, 'rev': rev, 'size': size}, f)
        if (progress is not None and offset > 0):
            progress(offset)

        failures = 0
        while (offset < size):
            headers = {'Range': f'bytes={offset}-'} if offset > 0 else {}
            try:
                resp = api.request_with_retry('GET', r['authrequest'][1], headers=headers, stream=True)
                if (resp.status_code == 200 and offset > 0):
                    # server ignored the range, start over
                    print('server ignored range request, restarting download')
                    if (progress is not None):
                        progress(-offset)
                    offset = 0
                    open(part_path, 'wb').close()
                elif (resp.status_code not in (200, 206)):
                    raise DownloadException(f'HTTP {resp.status_code}: {resp.text[:300]}')
                with open(part_path, 'r+b') as f:
                    f.seek(offset)
                    for data in resp.iter_content(chunk_size):
                        f.write(data)
                        offset += len(data)
                        failures = 0
                        if (progress is not None):
                            progress(len(data))
                resp.close()
            except (requests.exceptions.RequestException, DownloadException) as e:
                failures += 1
                if (failures > DOWNLOAD_RETRY):
                    raise DownloadException(f'download failed at {offset}/{size} bytes: {e}')
                print(f'\ndownload interrupted at {offset}/{size} ({type(e).__name__}), retry {failures}')
                time.sleep(2)
                try:
                    r = get_auth()  # fresh url in case the old one expired
                except Exception as e2:
                    print(f'getting download url failed: {e2}')
                    continue
                if (r['rev'] != rev):
                    raise DownloadException('remote file changed during download, please retry')
                continue
            if (offset < size):
                # stream ended early without an exception
                failures += 1
                if (failures > DOWNLOAD_RETRY):
                    raise DownloadException(f'download incomplete: {offset}/{size} bytes')

        actual = os.path.getsize(part_path)
        if (actual != size):
            raise DownloadException(f'size mismatch after download: local {actual}, remote {size}')
        os.replace(part_path, dest_path)
        try:
            os.remove(meta_path)
        except OSError:
            pass
        return size

    def download_file(self, file_id: str, stream=False):
        '''
            download as bytes
            if stream=True, return request object, use r.iter_content(block_size) to iterate
        '''
        self._check_token()
        r = api.post_json(self._make_url('/file/osdownload'), {
            'docid': file_id,
            'authtype': 'QUERY_STRING',
        }, tokenid=self._tokenid)
        url = r['authrequest'][1]
        if (stream):
            return api.get_file_stream(url)
        else:
            return api.get_file(url)

    def rename_file(self, file_id: str, new_name: str, rename_on_dup=False) -> str:
        ''' returns new name if rename_on_dup '''
        self._check_token()
        r = api.post_json(self._make_url('/file/rename'), {
            'docid': file_id,
            'name': new_name,
            'ondup': 2 if rename_on_dup else 1,
        }, tokenid=self._tokenid)
        if (rename_on_dup):
            return r['name']
        else:
            return None

    def move_file(self, file_id: str, dest_dir_id: str, rename_on_dup=False, overwrite_on_dup=False) -> str:
        ''' returns new docid. returns (docid, name) if rename_on_dup '''
        self._check_token()
        ondup = 1
        if (rename_on_dup):
            ondup = 2
        elif (overwrite_on_dup):
            ondup = 3
        try:
            r = api.post_json(self._make_url('/file/move'), {
                'docid': file_id,
                'destparent': dest_dir_id,
                'ondup': ondup,
            }, tokenid=self._tokenid)
        except api.ApiException as e:
            if (e.err is not None and (e.err['errcode'] in [403019])): # not used in v7
                raise MoveToChildDirectoryException()
            else:
                raise
        if (ondup == 2):
            return r['docid'], r['name']
        else:
            return r['docid']
    
    def copy_file(self, file_id: str, dest_dir_id: str, rename_on_dup=False, overwrite_on_dup=False) -> str:
        ''' returns new docid. returns (docid, name) if rename_on_dup '''
        self._check_token()
        ondup = 1
        if (rename_on_dup):
            ondup = 2
        elif (overwrite_on_dup):
            ondup = 3
        try:
            r = api.post_json(self._make_url('/file/copy'), {
                'docid': file_id,
                'destparent': dest_dir_id,
                'ondup': ondup,
            }, tokenid=self._tokenid)
        except api.ApiException as e:
            if (e.err is not None and (e.err['errcode'] in [403019])): # not used in v7
                raise MoveToChildDirectoryException()
            else:
                raise
        if (ondup == 2):
            return r['docid'], r['name']
        else:
            return r['docid']

    # dir
    def create_dir(self, parent_dir_id: str, name: str) -> str:
        '''returns docid'''
        self._check_token()
        r = api.post_json(self._make_url('/dir/create'), {
            'docid': parent_dir_id,
            'name': name,
        }, tokenid=self._tokenid)
        return r['docid']
    
    def create_dirs(self, parent_dir_id: str, dirs: str) -> str:
        '''returns docid'''
        self._check_token()
        r = api.post_json(self._make_url('/dir/createmultileveldir'), {
            'docid': parent_dir_id,
            'path': dirs,
        }, tokenid=self._tokenid)
        return r['docid']
    
    def create_dirs_by_path(self, dirs: str) -> str:
        '''use create_dirs to create multilevel dir'''
        self._check_token()
        sp = dirs.strip('/').split('/')
        root_dir_id = self.get_resource_id(sp[0])
        if (root_dir_id is None):
            raise InvalidRootException('root dir does not exist')
        if (len(sp) == 1):
            return root_dir_id
        return self.create_dirs(root_dir_id, '/'.join(sp[1:]))
    
    def delete_dir(self, dir_id: str):
        self._check_token()
        r = api.post_json(self._make_url('/dir/delete'), {
            'docid': dir_id,
        }, tokenid=self._tokenid)
    
    def list_dir(self, dir_id: str, by: str=None, sort: str=None, with_attr: bool=False):
        '''
        by: name/size/time (default:docid)
        
        sort: asc/desc (default:asc)

        return dirs, files
        [
            {
                "docid": "gns://xxx",
                "name": "file1",
                "rev": "F245E03387174B568D4666218555AB2D",
                "size": 32563,
                "modified": 1380502294452719,
                'create_time': 1645363786968509
            }, ...
        ]
        '''
        # ([], 
        # [{
        # 'client_mtime': 1645363797561821, 
        # 'create_time': 1645363786968509, 
        # 'creator': '刘卓然_18376268', 
        # 'csflevel': 5, 
        # 'docid': 'gns://E7CF5FB1AE8447CF85E6CFCBC12717EB/C9215A0A4D6243878FA8CDB1CFC02989/669D9B87BF964B3381000FC9C7566776', 
        # 'duedate': -1, 
        # 'editor': '刘卓然_18376268', 
        # 'modified': 1645363797561821, 
        # 'name': 'test2.txt', 
        # 'rev': '5D545BB6CBB04EC88EC31A3EE6A93550', 
        # 'size': 4
        # }]
        # )
        self._check_token()
        d = {
            'docid': dir_id,
            'attr': bool(with_attr),  # server now validates the type, a string is rejected
        }
        if (by is not None):
            d['by'] = by
        if (sort is not None):
            d['sort'] = sort
        r = api.post_json(self._make_url('/dir/list'), d, tokenid=self._tokenid)
        return r['dirs'], r['files']


    # share
    def get_link(self, docid: str) -> LinkInfoData:
        '''returns None if no opened link'''
        self._check_token()
        r = api.post_json(self._make_url('/link/getdetail'), {
            'docid': docid,
        }, tokenid=self._tokenid)
        if (r['link'] == ''):
            return None
        res = LinkInfoData()
        res.link = r['link']
        res.password = r['password']
        res.endtime = r['endtime']
        res.perm = r['perm']
        res.limittimes = r['limittimes']
        return res

    def create_link(self, docid: str, end_time: int=None, limit_times: int=-1,  
        enable_pass=False, allow_view=True, allow_download=True, allow_upload=False) -> LinkInfoData:
        if (allow_download):
            allow_view = True
        perm_int = 1 * allow_view + 2 * allow_download + 4 * allow_upload
        
        self._check_token()
        d = {
            'docid': docid,
            'open': enable_pass,
            'limittimes': limit_times,
            'perm': perm_int,
        }
        if (end_time is not None):
            d['endtime'] = end_time
        r = api.post_json(self._make_url('/link/open'), d, tokenid=self._tokenid)
        if (r['result'] == 0):
            res = LinkInfoData()
            res.link = r['link']
            res.password = r['password']
            res.endtime = r['endtime']
            res.perm = r['perm']
            res.limittimes = r['limittimes']
            return res
        else:
            raise NeedReviewException()
        
    def modify_link(self, docid: str, end_time: int, limit_times: int=-1, 
        enable_pass=False, allow_view=True, allow_download=True, allow_upload=False) -> LinkInfoData:
        if (allow_download):
            allow_view = True
        perm_int = 1 * allow_view + 2 * allow_download + 4 * allow_upload
        
        self._check_token()
        r = api.post_json(self._make_url('/link/set'), {
            'docid': docid,
            'open': enable_pass,
            'limittimes': limit_times,
            'endtime': end_time,
            'perm': perm_int,
        }, tokenid=self._tokenid)
        if (r['result'] == 0):
            res = LinkInfoData()
            res.link = r['link']
            res.password = r['password']
            res.endtime = r['endtime']
            res.perm = r['perm']
            res.limittimes = r['limittimes']
            return res
        else:
            raise NeedReviewException()
    
    def delete_link(self, docid: str):
        self._check_token()
        r = api.post_json(self._make_url('/link/close'), {
            'docid': docid,
        }, tokenid=self._tokenid)







    def _make_url(self, dir: str):
        if (not dir.startswith('/')):
            dir = '/' + dir
        return self.base_url + dir







class ApiLinkManager():

    name: str = None
    size: int = None
    docid: str = None
    link_info: LinkInfoData = None

    def __init__(self, host: str, link_id: str, password: str=None):
        self.base_url = f'https://{host}:443/api/efast/v1'
        self.host = host
        self.link_info = LinkInfoData()
        self.link_info.link = link_id
        self.link_info.password = password
        
        # get link info
        r = api.post_json(self._make_url('/link/get'), {
            'link': self.link_info.link,
            'password': self.link_info.password,
        })
        self.name = r['name']
        self.size = r['size']
        self.docid = r['docid']
        self.link_info.perm = r['perm']
        self.link_info.endtime = r['endtime']
    
    def list_dir(self, dir_id: str=None, by: str=None, sort: str=None, with_attr: bool=False):
        '''
        by: name/size/time (default:docid)
        
        sort: asc/desc (default:asc)
        '''
        if (dir_id is None):
            dir_id = self.docid
        d = {
            'link': self.link_info.link,
            'password': self.link_info.password,
            'docid': dir_id,
        }
        if (by is not None):
            d['by'] = by
        if (sort is not None):
            d['sort'] = sort
        r = api.post_json(self._make_url('/link/listdir'), d)
        return r['dirs'], r['files']






    
    def _make_url(self, dir: str):
        if (not dir.startswith('/')):
            dir = '/' + dir
        return self.base_url + dir


