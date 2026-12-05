
import requests
import json
import os
import time


def _env_float(name: str, default: float) -> float:
    val = os.environ.get(name)
    if (val is None or val == ''):
        return default
    try:
        return float(val)
    except ValueError:
        print(f'invalid {name}={val!r}, using default {default}')
        return default


# TLS verification
# default: certifi CA bundle. the server chain changed to GlobalSign R46 (2025),
# the previously bundled GlobalSign R3 chain no longer validates.
# override: BHPAN_CA_BUNDLE=/path/to/ca.pem, or BHPAN_CA_BUNDLE=0 to disable verification (not recommended).
def _get_verify():
    v = os.environ.get('BHPAN_CA_BUNDLE')
    if (v is None or v == ''):
        return True
    if (v.lower() in ('0', 'false', 'no')):
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        return False
    return v

VERIFY = _get_verify()

# timeouts in seconds: (connect, read). read timeout is the max idle time between bytes, not total time.
CONNECT_TIMEOUT = _env_float('BHPAN_CONNECT_TIMEOUT', 10)
READ_TIMEOUT = _env_float('BHPAN_READ_TIMEOUT', 60)
TIMEOUT = (CONNECT_TIMEOUT, READ_TIMEOUT)

MAX_RETRY = 10
RETRY_DELAY = 1


class ApiException(Exception):

    def __init__(self, err, *args: object) -> None:
        super().__init__(*args)
        self.err = err


def err_code(e):
    '''error code of an ApiException, None if absent. v7 uses "code", older servers used "errcode"'''
    err = getattr(e, 'err', None)
    if (not isinstance(err, dict)):
        return None
    return err.get('code', err.get('errcode'))


def _raise_for_status(r: requests.Response, ok_codes=(200,)):
    if (r.status_code not in ok_codes):
        j = None
        try:
            j = r.json()
        except Exception:
            pass
        raise ApiException(j, 'api returned HTTP %s\n%s' % (r.status_code, r.text))


def _request_with_retry(method, url, *, session=None, **kwargs):
    '''
    retry on 503 and on connection errors (including connect timeout).
    read timeouts are retried only for idempotent methods (GET/PUT): a POST may already have taken effect.
    note: behind a transparent (TUN / fake-ip) proxy an unreachable server usually shows up as a
    read timeout during the TLS handshake rather than a connect error.
    '''
    requests_ = session if session is not None else requests
    kwargs.setdefault('verify', VERIFY)
    kwargs.setdefault('timeout', TIMEOUT)
    if (method.upper() in ('GET', 'PUT', 'HEAD')):
        retry_exc = (requests.exceptions.ConnectionError, requests.exceptions.Timeout)
    else:
        retry_exc = (requests.exceptions.ConnectionError,)
    last_exc = None
    r = None
    for retry in range(MAX_RETRY):
        try:
            r = requests_.request(method, url, **kwargs)
        except requests.exceptions.SSLError:
            # certificate problems will not go away by retrying
            raise
        except retry_exc as e:
            # since v7 the server will occasionally not respond
            last_exc = e
            r = None
            print(f'{type(e).__name__}, retry: {retry+1}')
            time.sleep(RETRY_DELAY)
            continue
        if (r.status_code != 503):
            return r
        print('503 server busy, retry:', retry+1)
        time.sleep(RETRY_DELAY)
    if (r is not None):
        return r
    raise last_exc


request_with_retry = _request_with_retry


def post_raw(url: str, json_obj, tokenid: str=None):
    '''like post_json, but returns the Response object (for non-json responses)'''
    headers = {
        'Content-Type': 'application/json',
    }
    if (tokenid is not None):
        headers['Authorization'] = 'Bearer ' + tokenid
    r = _request_with_retry('POST', url, headers=headers, data=json.dumps(json_obj))
    _raise_for_status(r, (200, 201))
    return r


def post_json(url: str, json_obj, tokenid: str=None, *, session: requests.Session=None):
    j = json.dumps(json_obj)
    headers = {
        'Content-Type': 'application/json',
    }
    if (tokenid is not None):
        headers['Authorization'] = 'Bearer ' + tokenid
    r = _request_with_retry('POST', url, session=session, headers=headers, data=j)
    _raise_for_status(r, (200, 201))
    if (r.text == ''):
        return None
    return r.json()


def get_url(url: str, tokenid: str=None):
    headers = dict()
    if (tokenid is not None):
        headers['Authorization'] = 'Bearer ' + tokenid
    r = _request_with_retry('GET', url, headers=headers)
    _raise_for_status(r)
    if (r.text == ''):
        return None
    return r.json()


def put_file(url: str, headers: dict, content: bytes):
    return _request_with_retry('PUT', url, headers=headers, data=content)


def put_file_stream(url: str, headers: dict, content_stream):
    # a partially consumed stream can not be resent, so no retry here
    return requests.put(url, headers=headers, data=content_stream, verify=VERIFY, timeout=TIMEOUT)


def get_file(url: str):
    return _request_with_retry('GET', url).content


def get_file_stream(url: str):
    return _request_with_retry('GET', url, stream=True)
