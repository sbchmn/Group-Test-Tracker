import hashlib
import io
import ipaddress
import json
import logging
import re
import socket
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ..storage import get_storage_settings, read_result_file
from .types import AnalysisDocument, AnalysisPage


MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
MAX_IMAGE_PIXELS = 50_000_000
MAX_RENDERED_PDF_BYTES = 40 * 1024 * 1024
MAX_HTML_CANDIDATES = 5
SUPPORTED_MIME_BY_FORMAT = {
    'JPEG': 'image/jpeg',
    'PNG': 'image/png',
    'WEBP': 'image/webp',
    'GIF': 'image/gif',
    'PDF': 'application/pdf',
}
logger = logging.getLogger(__name__)


class SourceError(RuntimeError):
    code = 'source_error'
    transient = False

    def __init__(self, safe_message):
        super().__init__(safe_message)
        self.safe_message = safe_message


class TransientSourceError(SourceError):
    code = 'source_transient'
    transient = True


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._ignored = 0

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style', 'noscript', 'svg'}:
            self._ignored += 1

    def handle_endtag(self, tag):
        if tag in {'script', 'style', 'noscript', 'svg'} and self._ignored:
            self._ignored -= 1

    def handle_data(self, data):
        if not self._ignored:
            value = ' '.join(data.split())
            if value:
                self.parts.append(value)


class _AssetExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.assets = []
        self._link = None
        self._ignored = 0

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style', 'noscript', 'svg'}:
            self._ignored += 1
            return
        if self._ignored:
            return
        attrs = dict(attrs)
        if tag == 'a':
            self._link = (attrs, [])
        elif tag in {'img', 'iframe', 'embed', 'object'}:
            if self._link and attrs.get('alt'):
                self._link[1].append(attrs['alt'])
            self.assets.append((tag, attrs, ''))

    def handle_endtag(self, tag):
        if tag in {'script', 'style', 'noscript', 'svg'} and self._ignored:
            self._ignored -= 1
        elif not self._ignored and tag == 'a' and self._link:
            attrs, text = self._link
            self.assets.append(('a', attrs, ' '.join(text)))
            self._link = None

    def handle_data(self, data):
        if not self._ignored and self._link:
            self._link[1].append(data)


def _max_source_bytes(settings):
    storage_limit = int(get_storage_settings()['max_upload_size_mb'] * 1024 * 1024)
    analysis_limit = int(settings['max_document_mb'] * 1024 * 1024)
    return min(storage_limit, analysis_limit)


def _safe_public_url(value):
    try:
        parsed = urlsplit(str(value or '').strip())
    except ValueError as exc:
        raise SourceError('The result link is invalid.') from exc
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password:
        raise SourceError('Only public HTTP or HTTPS result links are supported.')
    try:
        port = parsed.port
    except ValueError as exc:
        raise SourceError('The result link uses an invalid port.') from exc
    if port is not None and port not in {80, 443}:
        raise SourceError('The result link uses an unsupported port.')
    try:
        addresses = socket.getaddrinfo(parsed.hostname, port or (443 if parsed.scheme == 'https' else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise TransientSourceError('The result host could not be resolved.') from exc
    if not addresses:
        raise TransientSourceError('The result host could not be resolved.')
    for address in addresses:
        ip = ipaddress.ip_address(address[4][0])
        if not ip.is_global:
            raise SourceError('The result link does not resolve to a public address.')
    return parsed


def _assert_public_peer(response):
    """Recheck the connected peer to close the DNS-check/DNS-connect rebinding gap."""
    raw = getattr(getattr(response, 'fp', None), 'raw', None)
    sock = getattr(raw, '_sock', None)
    try:
        peer = ipaddress.ip_address(sock.getpeername()[0])
    except Exception as exc:
        raise SourceError('The result source network address could not be verified.') from exc
    if not peer.is_global:
        raise SourceError('The result source connected to a non-public address.')


def _fetch_url(url, max_bytes, timeout, *, data=None, headers=None, allow_redirects=True):
    opener = build_opener(_NoRedirect())
    current = str(url).strip()
    for redirect_count in range(MAX_REDIRECTS + 1):
        _safe_public_url(current)
        request_headers = {'User-Agent': 'GroupTestTracker-ResultAnalysis/1.0', 'Accept': 'text/html,application/pdf,image/*'}
        request_headers.update(headers or {})
        request = Request(current, data=data, headers=request_headers)
        try:
            response = opener.open(request, timeout=timeout)
        except HTTPError as exc:
            if exc.code in {401, 403}:
                raise SourceError('The result page denied access or requires browser verification.') from exc
            if exc.code in {301, 302, 303, 307, 308}:
                if data is not None or not allow_redirects:
                    raise SourceError('The laboratory verification endpoint redirected unexpectedly.') from exc
                _assert_public_peer(exc)
                if redirect_count >= MAX_REDIRECTS:
                    raise SourceError('The result link redirected too many times.')
                location = exc.headers.get('Location')
                if not location:
                    raise SourceError('The result link returned an invalid redirect.')
                current = urljoin(current, location)
                continue
            if exc.code in {408, 425, 429} or exc.code >= 500:
                raise TransientSourceError('The result page is temporarily unavailable.') from exc
            raise SourceError('The result page could not be downloaded.') from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise TransientSourceError('The result page is temporarily unavailable.') from exc

        _assert_public_peer(response)
        declared = response.headers.get('Content-Length')
        if declared:
            try:
                if int(declared) > max_bytes:
                    raise SourceError('The result source exceeds the analysis size limit.')
            except ValueError:
                pass
        payload = response.read(max_bytes + 1)
        if len(payload) > max_bytes:
            raise SourceError('The result source exceeds the analysis size limit.')
        return payload, str(response.headers.get_content_type() or ''), response.geturl()
    raise SourceError('The result link redirected too many times.')


def _sniff(payload, declared_type=''):
    if payload.startswith(b'%PDF-'):
        return 'application/pdf', 'PDF'
    try:
        from PIL import Image, UnidentifiedImageError
        with Image.open(io.BytesIO(payload)) as image:
            image_format = str(image.format or '').upper()
            width, height = image.size
            if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                raise SourceError('The result image dimensions are invalid or too large.')
            if image_format in SUPPORTED_MIME_BY_FORMAT:
                return SUPPORTED_MIME_BY_FORMAT[image_format], image_format
    except SourceError:
        raise
    except (UnidentifiedImageError, OSError):
        pass
    if declared_type.split(';', 1)[0].strip().lower() == 'text/html' or payload.lstrip().lower().startswith((b'<!doctype html', b'<html')):
        return 'text/html', 'HTML'
    raise SourceError('The result source is not a supported PDF, image, or HTML page.')


_REPORT_WORDS = re.compile(r'\b(?:coa|certificate|certification|report|results?)\b', re.I)
_DOWNLOAD_WORDS = re.compile(r'\b(?:download|view|open)\b', re.I)
_DECORATIVE_WORDS = re.compile(
    r'\b(?:logo|icon|avatar|badge|banner|favicon|qr(?:code)?|chromatogram|spectrum)\b', re.I,
)
_REPORT_VALUES = re.compile(
    r'\b(?:purity|potency|identity|content|quantity|assay|endotoxin|sterility|bioburden|'
    r'moisture|solvents|hplc|analyte|concentration|specification|stability)\b',
    re.I,
)


def _looks_like_report(text):
    return bool(
        _REPORT_VALUES.search(text) and re.search(r'\d|\b(?:pass|fail|detected|confirmed|conforms)\b', text, re.I)
        or re.search(r'\bresults?\s*[:\-]\s*(?:\d|pass\b|fail\b|confirmed\b)', text, re.I)
    )


def _html_asset_candidates(base_url, payload):
    parser = _AssetExtractor()
    parser.feed(payload.decode('utf-8', errors='replace'))
    base_host = urlsplit(base_url).hostname
    candidates = []
    for tag, attrs, label in parser.assets[:100]:
        raw = (attrs.get('href') if tag == 'a' else
               attrs.get('data') if tag == 'object' else
               attrs.get('src') or attrs.get('data-src') or attrs.get('data-original'))
        if not raw:
            continue
        try:
            candidate = urljoin(base_url, raw)
            parsed = urlsplit(candidate)
        except ValueError:
            continue
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
            continue
        description = ' '.join((parsed.path.replace('_', ' ').replace('-', ' '), label,
                                attrs.get('title') or '', attrs.get('alt') or '',
                                attrs.get('aria-label') or ''))
        if _DECORATIVE_WORDS.search(description):
            continue
        path = parsed.path.lower()
        is_pdf = path.endswith('.pdf') or (attrs.get('type') or '').lower() == 'application/pdf'
        is_image = path.endswith(('.png', '.jpg', '.jpeg', '.webp', '.gif'))
        report_label = bool(_REPORT_WORDS.search(description))
        download_label = bool(_DOWNLOAD_WORDS.search(description))
        if tag == 'a':
            strong = report_label and (is_pdf or is_image or download_label or 'download' in attrs)
            strong = strong or (is_pdf and (download_label or 'download' in attrs))
        elif tag in {'iframe', 'embed', 'object'}:
            strong = is_pdf or report_label
        else:
            strong = report_label
        if strong:
            priority = 0 if is_pdf or tag != 'img' else 1
        elif tag == 'img' and is_image and parsed.hostname == base_host:
            priority = 2
        else:
            continue
        if not any(item[1] == candidate for item in candidates):
            candidates.append((priority, candidate))
    candidates.sort(key=lambda item: item[0])
    return candidates[:MAX_HTML_CANDIDATES]


def _structured_document(report):
    text = json.dumps(report, ensure_ascii=False)
    if len(text) > 200_000:
        raise SourceError('The laboratory verification response exceeds the analysis text limit.')
    normalized = text.encode('utf-8')
    return AnalysisDocument('text/plain', normalized, hashlib.sha256(normalized).hexdigest(), text)


def _ils_portal_document(url, max_bytes, timeout):
    parsed = urlsplit(url)
    if parsed.hostname != 'portal.ils-lab.com' or parsed.scheme != 'https':
        return None
    match = re.fullmatch(r'/verify/([A-Za-z0-9_-]{1,128})/?', parsed.path)
    if not match:
        return None
    query = urlencode({'input': json.dumps({'json': {'qrCodeId': match.group(1)}}, separators=(',', ':'))})
    api_url = 'https://portal.ils-lab.com/api/trpc/publicCoa.getByQrCode?' + query
    payload, _, _ = _fetch_url(api_url, min(max_bytes, MAX_HTML_BYTES), timeout)
    try:
        result = json.loads(payload)['result']['data']['json']
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise SourceError('The laboratory returned an invalid verification response.') from exc
    if not isinstance(result, dict) or result.get('accessStatus'):
        raise SourceError('The laboratory report is not available for public analysis.')
    if result.get('isDemo'):
        raise SourceError('Demonstration laboratory reports cannot be analyzed as actual results.')
    if any(result.get(key) for key in (
        'portalAddonResults', 'blendComposition', 'isBlendPresentation', 'blendSnapshot', 'blendNpcOverride',
        'conformity', 'heavyMetals', 'heavyMetalsPresentation', 'endotoxinResults', 'sterilityResults',
        'sterilityCultureVials', 'hasEndotoxinOrdered', 'hasSterilityOrdered', 'isFullPanel',
        'consolidated', 'declaredOverallOutcome', 'editionScopeStatement',
    )):
        raise SourceError('This laboratory report contains additional sections that require an uploaded certificate.')
    rows = result.get('testResults')
    if not isinstance(rows, list) or len(rows) > 200:
        raise SourceError('The laboratory verification response does not contain supported report results.')
    if any(
        not isinstance(row, dict) or row.get('resultNotes') or row.get('resultData')
        or str(row.get('status') or '').upper() == 'INCONCLUSIVE'
        for row in rows
    ):
        raise SourceError('This laboratory report contains additional result details that require an uploaded certificate.')
    fields = ('analyte', 'limit', 'result', 'unit', 'status')
    visible_rows = [
        {key: row[key] for key in fields if isinstance(row.get(key), (str, int, float))}
        for row in rows
        if isinstance(row, dict) and not row.get('hiddenOnCertificate')
    ]
    if any(
        not isinstance(row.get('analyte'), str) or not row['analyte'].strip()
        or (row.get('result') in (None, '') and row.get('status') in (None, ''))
        for row in visible_rows
    ):
        raise SourceError('The laboratory verification response contains incomplete report results.')
    report = {
        key: result[key] for key in ('product', 'lotNumber', 'sampleReceived', 'analysisConfirmed', 'testTypeName')
        if isinstance(result.get(key), str)
    }
    report['testResults'] = visible_rows
    fentanyl = result.get('fentanylLine')
    if isinstance(fentanyl, dict):
        report['fentanylLine'] = {
            key: fentanyl[key] for key in ('analyte', 'specification', 'result', 'unit', 'status')
            if isinstance(fentanyl.get(key), str)
        }
    if not visible_rows and not report.get('fentanylLine'):
        raise SourceError('The laboratory verification response does not contain supported report results.')
    return _structured_document(report)


def _nexora_report(url, max_bytes, timeout):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname != 'nexoralaboratories.net' or parsed.path.rstrip('/') != '/pages/coa':
        return None
    try:
        query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=50)
    except ValueError as exc:
        raise SourceError('The laboratory verification link is invalid.') from exc
    numbers, codes = query.get('coa', []), query.get('code', [])
    if len(numbers) != 1 or len(codes) != 1:
        raise SourceError('The laboratory verification link is incomplete.')
    number, code = numbers[0].strip().upper(), codes[0].strip().upper()
    if (not re.fullmatch(r'(?:TEST-)?NXL-[0-9]{4}-[0-9]{6}', number)
            or not re.fullmatch(r'[A-Z0-9 -]{12,20}', code)
            or len(re.sub(r'[^A-Z0-9]', '', code)) != 12):
        raise SourceError('The laboratory verification link is invalid.')
    body = json.dumps({'coa_number': number, 'verification_code': code}).encode('utf-8')
    payload, _, _ = _fetch_url(
        'https://yybhaobzcdgspmvybyaz.supabase.co/functions/v1/verify-coa',
        min(max_bytes, MAX_HTML_BYTES), timeout, data=body,
        headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
        allow_redirects=False,
    )
    try:
        result = json.loads(payload)
    except (ValueError, TypeError, RecursionError) as exc:
        raise SourceError('The laboratory returned an invalid verification response.') from exc
    if not isinstance(result, dict) or result.get('verified') is not True:
        raise SourceError('The laboratory could not verify this report.')
    status = result.get('status')
    if status is not None and not isinstance(status, str):
        raise SourceError('The laboratory returned an invalid report status.')
    if status in {'superseded', 'revoked', 'under_correction'}:
        raise SourceError('The laboratory report has been replaced, withdrawn, or is under correction.')
    view = result.get('view')
    if not isinstance(view, dict) or view.get('available') is not True or not isinstance(view.get('url'), str):
        raise SourceError('The verified laboratory report is not available for viewing.')
    try:
        pdf_url = urlsplit(view['url'])
    except ValueError as exc:
        raise SourceError('The laboratory returned an invalid report link.') from exc
    if pdf_url.scheme != 'https' or not pdf_url.hostname or pdf_url.username or pdf_url.password:
        raise SourceError('The laboratory returned an invalid report link.')
    report, declared, _ = _fetch_url(view['url'], max_bytes, timeout)
    content_type, _ = _sniff(report, declared)
    if content_type != 'application/pdf':
        raise SourceError('The verified laboratory report is not a PDF.')
    return report, declared


class _SteriModuleExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.modules = []

    def handle_starttag(self, tag, attrs):
        if tag != 'link':
            return
        attrs = dict(attrs)
        href = attrs.get('href') or ''
        if ('modulepreload' in (attrs.get('rel') or '').lower().split()
                and re.fullmatch(r'/assets/public-coa\.functions-[A-Za-z0-9_-]+\.js', href)):
            self.modules.append(href)


def _decode_seroval(node, depth=0):
    if depth > 30 or not isinstance(node, dict):
        raise SourceError('The laboratory returned an unsupported verification response.')
    kind = node.get('t')
    if type(kind) is not int:
        raise SourceError('The laboratory returned an unsupported verification response.')
    if kind == 1 and isinstance(node.get('s'), str):
        return node['s']
    if kind == 2 and type(node.get('s')) is int and node['s'] in {0, 1, 2, 3}:
        return {0: None, 1: None, 2: True, 3: False}[node['s']]
    if kind == 9 and isinstance(node.get('a'), list):
        return [_decode_seroval(item, depth + 1) for item in node['a']]
    if kind in {10, 11} and isinstance(node.get('p'), dict):
        keys, values = node['p'].get('k'), node['p'].get('v')
        if (isinstance(keys, list) and isinstance(values, list) and len(keys) == len(values)
                and all(isinstance(key, str) for key in keys) and len(keys) == len(set(keys))):
            return {key: _decode_seroval(value, depth + 1) for key, value in zip(keys, values)}
    raise SourceError('The laboratory returned an unsupported verification response.')


def _steri_report_document(url, page, max_bytes, timeout):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname != 'sterigenixanalytical.com':
        return None
    match = re.fullmatch(r'/verify/([A-Za-z0-9.:-]{1,100})/?', parsed.path)
    if not match:
        return None
    parser = _SteriModuleExtractor()
    parser.feed(page.decode('utf-8', errors='replace'))
    if len(parser.modules) != 1:
        raise SourceError('The laboratory verification page uses an unsupported format.')
    module_url = urljoin('https://sterigenixanalytical.com', parser.modules[0])
    module, _, _ = _fetch_url(module_url, min(max_bytes, MAX_HTML_BYTES), timeout, allow_redirects=False)
    function_ids = re.findall(rb'\.handler\(\s*[A-Za-z_$][\w$]*\(\s*["\']([a-f0-9]{64})["\']\s*\)\s*\)', module)
    if len(function_ids) != 1:
        raise SourceError('The laboratory verification page uses an unsupported format.')
    identifier = match.group(1)
    request_data = {
        't': {'t': 10, 'i': 0, 'p': {'k': ['data'], 'v': [
            {'t': 10, 'i': 1, 'p': {'k': ['identifier'], 'v': [{'t': 1, 's': identifier}]}, 'o': 0}
        ]}, 'o': 0},
        'f': 127, 'm': [],
    }
    query = urlencode({'payload': json.dumps(request_data, separators=(',', ':'))})
    endpoint = 'https://sterigenixanalytical.com/_serverFn/' + function_ids[0].decode('ascii') + '?' + query
    payload, _, _ = _fetch_url(
        endpoint, min(max_bytes, MAX_HTML_BYTES), timeout,
        headers={'Accept': 'application/json', 'x-tsr-serverFn': 'true'}, allow_redirects=False,
    )
    try:
        response = _decode_seroval(json.loads(payload))
    except (ValueError, TypeError, RecursionError) as exc:
        raise SourceError('The laboratory returned an invalid verification response.') from exc
    if not isinstance(response, dict) or response.get('error') is not None:
        raise SourceError('The laboratory could not verify this report.')
    result = response.get('result')
    if not isinstance(result, dict) or result.get('is_published') is not True or result.get('status') != 'released':
        raise SourceError('The laboratory report is not available for public analysis.')
    sections = result.get('sections')
    if not isinstance(sections, list) or not sections or len(sections) > 50:
        raise SourceError('The laboratory verification response does not contain supported report results.')
    allowed = {'key', 'title', 'method', 'tables', 'summary', 'identity', 'page_label', 'report_label'}
    normalized_sections = []
    seen_kinds = set()
    for section in sections:
        if not isinstance(section, dict) or set(section) - allowed:
            raise SourceError('This laboratory report contains unsupported sections.')
        if (not isinstance(section.get('title'), str)
                or not isinstance(section.get('method'), list)
                or not isinstance(section.get('tables'), list)
                or not isinstance(section.get('identity'), list)
                or not isinstance(section.get('summary'), str)):
            raise SourceError('The laboratory verification response contains incomplete report sections.')
        title = section['title'].strip().lower()
        kind = next((name for name, labels in (
            ('sample', ('sample information', 'sample info', 'identity')),
            ('results', ('test results', 'results', 'assay', 'purity')),
            ('metals', ('heavy metal screening', 'heavy metals', 'metals')),
            ('conformity', ('batch conformity results', 'conformity', 'specification')),
        ) if any(label in title for label in labels)), None)
        if (kind is None or kind in seen_kinds or section['method'] or section['summary']
                or len(section['tables']) > 1 or (kind == 'sample' and section['tables'])
                or (kind != 'sample' and section['identity'])):
            raise SourceError('This laboratory report contains unsupported sections.')
        seen_kinds.add(kind)
        for table in section['tables']:
            if (not isinstance(table, dict) or set(table) - {'title', 'columns', 'rows'}
                    or not isinstance(table.get('title'), str) or not isinstance(table.get('columns'), list)
                    or not isinstance(table.get('rows'), list)
                    or not all(isinstance(column, str) for column in table['columns'])):
                raise SourceError('This laboratory report contains unsupported result tables.')
            for row in table['rows']:
                if (not isinstance(row, dict) or set(row) - {'cells', 'status'}
                        or not isinstance(row.get('cells'), list)
                        or len(row['cells']) != len(table['columns'])
                        or not all(isinstance(cell, str) for cell in row['cells'])
                        or not isinstance(row.get('status'), str)):
                    raise SourceError('This laboratory report contains unsupported result rows.')
        if not all(
            isinstance(item, dict) and set(item) <= {'label', 'value'}
            and isinstance(item.get('label'), str) and isinstance(item.get('value'), str)
            for item in section['identity']
        ) or not all(isinstance(item, str) for item in section['method']):
            raise SourceError('This laboratory report contains unsupported result details.')
        normalized_sections.append({key: section[key] for key in ('title', 'tables', 'identity')})
    report = {'laboratory': 'SteriGenix Analytical'}
    report.update({
        key: result[key] for key in ('report_number', 'batch_number', 'product_name', 'test_date')
        if isinstance(result.get(key), str)
    })
    report['sections'] = normalized_sections
    if (not any(table['rows'] for section in normalized_sections for table in section['tables'])
            or not _looks_like_report(json.dumps(report, ensure_ascii=False))):
        raise SourceError('The laboratory verification response does not contain supported report results.')
    return _structured_document(report)


def _validate_allowed_format(image_format):
    if image_format == 'HTML':
        return
    allowed = get_storage_settings()['allowed_formats']
    if image_format not in allowed:
        raise SourceError(f'The result format {image_format} is not enabled in Storage settings.')


def _pdf_page_count(payload):
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(payload), strict=False)
        encrypted = reader.is_encrypted
        if encrypted and not reader.decrypt(''):
            raise SourceError('Password-protected PDF reports are not supported.')
        extracted = []
        for page in reader.pages:
            try:
                extracted.append(page.extract_text() or '')
            except Exception:
                extracted.append('')
        return len(reader.pages), '\n'.join(extracted), encrypted
    except SourceError:
        raise
    except ImportError as exc:
        raise SourceError('PDF analysis dependencies are not installed.') from exc
    except Exception:
        try:
            import pymupdf
            with pymupdf.open(stream=payload, filetype='pdf') as document:
                if document.needs_pass:
                    raise SourceError('Password-protected PDF reports are not supported.')
                encrypted = bool(document.metadata.get('encryption'))
                extracted = []
                for page in document:
                    try:
                        extracted.append(page.get_text() or '')
                    except Exception:
                        extracted.append('')
                return document.page_count, '\n'.join(extracted), encrypted
        except SourceError:
            raise
        except Exception as fallback_exc:
            raise SourceError('The PDF report is invalid or unreadable.') from fallback_exc


def _normalize_unlocked_pdf(payload, max_bytes):
    class BoundedOutput(io.BytesIO):
        exceeded = False

        def write(self, data):
            # PyMuPDF wraps callback exceptions, so report overflow after saving.
            if self.exceeded or self.tell() + len(data) > max_bytes:
                self.exceeded = True
                return len(data)
            return super().write(data)

    try:
        import pymupdf
        with pymupdf.open(stream=payload, filetype='pdf') as document:
            if document.needs_pass:
                raise SourceError('Password-protected PDF reports are not supported.')
            output = BoundedOutput()
            document.save(output, encryption=pymupdf.PDF_ENCRYPT_NONE, no_new_id=True)
            if output.exceeded:
                raise SourceError('The normalized PDF exceeds the analysis size limit.')
            return output.getvalue()
    except SourceError:
        raise
    except ImportError as exc:
        raise SourceError('PDF rendering dependencies are not installed.') from exc
    except Exception as exc:
        raise SourceError('The unlocked PDF report could not be prepared for analysis.') from exc


def _render_pdf_pages(payload, max_pages):
    try:
        import pymupdf
    except ImportError as exc:
        raise SourceError('PDF rendering dependencies are not installed.') from exc
    pages = []
    rendered_total = 0
    try:
        document = pymupdf.open(stream=payload, filetype='pdf')
        for index in range(min(document.page_count, max_pages)):
            pixmap = document.load_page(index).get_pixmap(matrix=pymupdf.Matrix(1.5, 1.5), alpha=False)
            image_bytes = pixmap.tobytes('png')
            if len(image_bytes) > 20 * 1024 * 1024:
                raise SourceError('A rendered PDF page exceeds the provider image limit.')
            rendered_total += len(image_bytes)
            if rendered_total > MAX_RENDERED_PDF_BYTES:
                raise SourceError('The rendered PDF exceeds the analysis image budget.')
            pages.append(AnalysisPage(index + 1, image_bytes, 'image/png'))
        document.close()
    except SourceError:
        raise
    except Exception as exc:
        raise SourceError('The PDF report could not be rendered safely.') from exc
    return tuple(pages)


def _convert_image_to_png(payload):
    try:
        from PIL import Image
        with Image.open(io.BytesIO(payload)) as image:
            converted = image.convert('RGB')
            output = io.BytesIO()
            converted.save(output, format='PNG', optimize=True)
            return output.getvalue()
    except Exception as exc:
        raise SourceError('The result image could not be normalized for the selected provider.') from exc


def prepare_document(payload, declared_type, settings, render_pdf=False):
    content_type, image_format = _sniff(payload, declared_type)
    _validate_allowed_format(image_format)
    source_text = ''
    pages = ()
    if content_type == 'application/pdf':
        page_count, source_text, encrypted = _pdf_page_count(payload)
        source_text = source_text[:200_000]
        if page_count < 1 or page_count > settings['max_pages']:
            raise SourceError(f'PDF reports must contain between 1 and {settings["max_pages"]} pages.')
        if encrypted:
            payload = _normalize_unlocked_pdf(payload, _max_source_bytes(settings))
        if render_pdf:
            pages = _render_pdf_pages(payload, settings['max_pages'])
    elif content_type == 'text/html':
        if len(payload) > MAX_HTML_BYTES:
            raise SourceError('The result webpage exceeds the HTML analysis limit.')
        parser = _TextExtractor()
        parser.feed(payload.decode('utf-8', errors='replace'))
        source_text = '\n'.join(parser.parts)[:200_000]
        if not source_text:
            raise SourceError('The result webpage did not contain readable report text.')
    elif content_type == 'image/gif':
        # Providers treat animation inconsistently; analyze only the first frame.
        from PIL import Image
        with Image.open(io.BytesIO(payload)) as image:
            first = image.convert('RGB')
            output = io.BytesIO()
            first.save(output, format='PNG', optimize=True)
            payload = output.getvalue()
            content_type = 'image/png'
    return AnalysisDocument(content_type, payload, hashlib.sha256(payload).hexdigest(), source_text, pages)


def acquire_run_source(run, provider_capabilities, analysis_settings):
    settings = {
        'max_document_mb': min(20, int(analysis_settings['max_document_mb'])),
        'max_pages': min(25, int(analysis_settings['max_pdf_pages'])),
    }
    max_bytes = _max_source_bytes(settings)
    if run.source_kind == 'upload':
        payload, declared = read_result_file(run.source_reference, max_bytes)
    else:
        timeout = analysis_settings['download_timeout_seconds']
        payload, declared, final_url = _fetch_url(run.source_reference, max_bytes, timeout)
        fetched_type, _ = _sniff(payload, declared)
        if fetched_type == 'text/html':
            if len(payload) > MAX_HTML_BYTES:
                raise SourceError('The result webpage exceeds the HTML analysis limit.')
            portal_document = _ils_portal_document(final_url, max_bytes, timeout)
            if portal_document is not None:
                return portal_document
            steri_document = _steri_report_document(final_url, payload, max_bytes, timeout)
            if steri_document is not None:
                return steri_document
            nexora_report = _nexora_report(final_url, max_bytes, timeout)
            if nexora_report is not None:
                payload, declared = nexora_report
            else:
                text_parser = _TextExtractor()
                text_parser.feed(payload.decode('utf-8', errors='replace'))
                has_report_text = _looks_like_report('\n'.join(text_parser.parts)[:200_000])
                candidates = _html_asset_candidates(final_url, payload)
                weak_count = sum(priority == 2 for priority, _ in candidates)
                last_error = None
                selected = False
                for priority, asset_url in candidates:
                    if (priority == 1 and has_report_text) or (priority == 2 and (has_report_text or weak_count != 1)):
                        continue
                    try:
                        asset_payload, asset_type, _ = _fetch_url(asset_url, max_bytes, timeout)
                        asset_content_type, asset_format = _sniff(asset_payload, asset_type)
                        if asset_content_type != 'text/html':
                            _validate_allowed_format(asset_format)
                            payload, declared = asset_payload, asset_type
                            selected = True
                            break
                        last_error = SourceError('The identified report link did not return a PDF or image.')
                    except SourceError as exc:
                        last_error = exc
                    if last_error:
                        logger.warning('AI operation=linked_report_fetch reason=%s type=%s', last_error.code, type(last_error).__name__)
                if not selected and not has_report_text:
                    if last_error is not None:
                        raise last_error
                    raise SourceError(
                        'The result page does not expose a readable report or an identifiable report file. '
                        'It may require JavaScript or browser verification.'
                    )
    document = prepare_document(payload, declared, settings, render_pdf=not provider_capabilities.direct_pdf)
    if document.content_type.startswith('image/') and document.content_type not in provider_capabilities.image_media_types:
        normalized = _convert_image_to_png(document.raw_bytes)
        document = AnalysisDocument(
            'image/png',
            normalized,
            hashlib.sha256(normalized).hexdigest(),
            document.source_text,
            document.pages,
        )
    return document
