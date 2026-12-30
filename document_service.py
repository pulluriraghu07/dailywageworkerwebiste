import hashlib
import hmac
import os
import re
import uuid


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PRIVATE_UPLOAD_DIR = os.path.join(BASE_DIR, 'private_uploads')
MAX_DOCUMENT_BYTES = int(os.environ.get('MAX_DOCUMENT_BYTES', str(5 * 1024 * 1024)) or (5 * 1024 * 1024))
MIN_DOCUMENT_BYTES = 16

ALLOWED_DOC_CATEGORIES = ('identity', 'skill', 'business', 'profile_photo')
ALLOWED_DOC_TYPES = (
    'aadhaar_card', 'voter_id', 'pan_card', 'driving_license',
    'trade_certificate', 'iti_diploma', 'experience_letter',
    'gst_certificate', 'company_registration', 'profile_photo', 'other'
)

EXT_TO_MIME = {
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.png': 'image/png',
    '.webp': 'image/webp',
    '.pdf': 'application/pdf',
}


def get_private_upload_dir() -> str:
    target = os.environ.get('PRIVATE_UPLOAD_DIR', '').strip() or DEFAULT_PRIVATE_UPLOAD_DIR
    os.makedirs(target, exist_ok=True)
    return target


def sanitize_filename(filename: str) -> str:
    base = os.path.basename(str(filename or '').replace('\\', '/')).strip()
    clean = re.sub(r'[^A-Za-z0-9._-]', '_', base)
    return clean[:120] or 'document'


def detect_magic_mime(raw_bytes: bytes) -> str:
    """Validates actual file header signatures rather than trusting client extension or Content-Type."""
    if not raw_bytes or len(raw_bytes) < 12:
        return ''
    if raw_bytes.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if raw_bytes.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if raw_bytes[:4] == b'RIFF' and raw_bytes[8:12] == b'WEBP':
        return 'image/webp'
    if raw_bytes.startswith(b'%PDF-'):
        return 'application/pdf'
    return ''


def validate_document_upload(filename: str, raw_bytes: bytes, declared_mime: str = '') -> dict:
    """Strict backend file extension, magic-byte signature, and file size validation."""
    clean_name = sanitize_filename(filename)
    _, ext = os.path.splitext(clean_name.lower())
    if ext not in EXT_TO_MIME:
        raise ValueError('Unsupported file format. Only JPG, JPEG, PNG, WEBP, or PDF files are allowed.')

    size_bytes = len(raw_bytes or b'')
    if size_bytes < MIN_DOCUMENT_BYTES:
        raise ValueError('Uploaded file is empty or corrupted.')
    if size_bytes > MAX_DOCUMENT_BYTES:
        max_mb = round(MAX_DOCUMENT_BYTES / (1024 * 1024), 1)
        raise ValueError(f'File exceeds maximum allowed size ({max_mb} MB).')

    detected_mime = detect_magic_mime(raw_bytes)
    if not detected_mime:
        raise ValueError('File content does not match a valid JPG, PNG, WEBP, or PDF signature.')

    expected_mime = EXT_TO_MIME[ext]
    if detected_mime != expected_mime:
        raise ValueError('File extension does not match actual file signature.')

    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    return {
        'original_filename': clean_name,
        'ext': ext,
        'mime_type': detected_mime,
        'file_size_bytes': size_bytes,
        'file_sha256': sha256_hex,
    }


def save_private_document(raw_bytes: bytes, ext: str) -> str:
    """Writes validated bytes under a random UUID filename inside a private non-public directory."""
    safe_ext = ext.lower() if ext.lower() in EXT_TO_MIME else '.bin'
    stored_name = f"verif_{uuid.uuid4().hex}{safe_ext}"
    upload_dir = os.path.abspath(get_private_upload_dir())
    dest_path = os.path.abspath(os.path.join(upload_dir, stored_name))
    if not dest_path.startswith(upload_dir + os.sep):
        raise ValueError('Invalid upload destination path.')
    with open(dest_path, 'wb') as f:
        f.write(raw_bytes)
    return stored_name


def read_private_document(stored_filename: str) -> bytes:
    """Reads stored private document safely preventing path traversal."""
    clean_stored = os.path.basename(str(stored_filename or ''))
    if not clean_stored or clean_stored != stored_filename:
        raise ValueError('Invalid document reference.')
    upload_dir = os.path.abspath(get_private_upload_dir())
    src_path = os.path.abspath(os.path.join(upload_dir, clean_stored))
    if not src_path.startswith(upload_dir + os.sep) or not os.path.isfile(src_path):
        raise FileNotFoundError('Verification document file not found on server.')
    with open(src_path, 'rb') as f:
        return f.read()


def delete_private_document(stored_filename: str):
    try:
        clean_stored = os.path.basename(str(stored_filename or ''))
        if not clean_stored or clean_stored != stored_filename:
            return
        upload_dir = os.path.abspath(get_private_upload_dir())
        src_path = os.path.abspath(os.path.join(upload_dir, clean_stored))
        if src_path.startswith(upload_dir + os.sep) and os.path.isfile(src_path):
            os.remove(src_path)
    except Exception:
        pass


def mask_identity_number(doc_type: str, raw_value: str, secret_key: str = '') -> tuple:
    """
    Applies Indian privacy/data-minimization rules:
    - Strips whitespace and returns masked ID (retaining only last 4 chars, e.g. 'XXXX XXXX 1234').
    - Computes optional keyed HMAC-SHA256 digest without ever persisting raw Aadhaar/PAN/ID strings.
    """
    clean = re.sub(r'\s+', '', str(raw_value or '')).upper()
    if not clean:
        return '', None
    tail = clean[-4:] if len(clean) >= 4 else clean
    if doc_type == 'aadhaar_card' or (clean.isdigit() and len(clean) == 12):
        masked = f"XXXX XXXX {tail}"
    else:
        pad = 'X' * max(4, min(8, len(clean) - len(tail)))
        masked = f"{pad}{tail}"

    key = (secret_key or 'labourlink-id-hash').encode('utf-8')
    digest = hmac.new(key, f"{doc_type}:{clean}".encode('utf-8'), hashlib.sha256).hexdigest()
    return masked, digest


def _is_subpath(child_path: str, parent_path: str) -> bool:
    try:
        c = os.path.abspath(child_path)
        p = os.path.abspath(parent_path)
        return c == p or c.startswith(p + os.sep)
    except Exception:
        return False


def get_storage_status() -> dict:
    """Returns non-secret private document storage configuration state."""
    raw_custom = os.environ.get('PRIVATE_UPLOAD_DIR', '').strip()
    target = os.path.abspath(raw_custom or DEFAULT_PRIVATE_UPLOAD_DIR)
    static_dir = os.path.abspath(os.path.join(BASE_DIR, 'static'))
    templates_dir = os.path.abspath(os.path.join(BASE_DIR, 'templates'))
    non_public = not (_is_subpath(target, static_dir) or _is_subpath(target, templates_dir))
    on_render = bool(os.environ.get('RENDER') or os.environ.get('RENDER_EXTERNAL_URL'))
    ephemeral_on_render = bool(on_render and not raw_custom)

    dir_exists = os.path.isdir(target)
    if not dir_exists and non_public:
        try:
            os.makedirs(target, exist_ok=True)
            dir_exists = os.path.isdir(target)
        except Exception:
            dir_exists = False
    writable = bool(dir_exists and os.access(target, os.W_OK | os.R_OK))

    return {
        'provider': 'private_disk',
        'custom_dir_configured': bool(raw_custom),
        'non_public': non_public,
        'writable': writable,
        'on_render': on_render,
        'ephemeral_on_render': ephemeral_on_render,
        'max_document_bytes': MAX_DOCUMENT_BYTES,
    }


def verify_storage_health() -> dict:
    """Performs a real write/read/delete probe in PRIVATE_UPLOAD_DIR and verifies non-public isolation."""
    st = get_storage_status()
    if not st['non_public']:
        return {**st, 'ok': False, 'error': 'PRIVATE_UPLOAD_DIR must not be inside static/ or templates/.'}
    if st['ephemeral_on_render']:
        return {
            **st,
            'ok': False,
            'error': 'Running on Render without persistent PRIVATE_UPLOAD_DIR; mount a Render Persistent Disk and set PRIVATE_UPLOAD_DIR.'
        }

    upload_dir = os.path.abspath(os.environ.get('PRIVATE_UPLOAD_DIR', '').strip() or DEFAULT_PRIVATE_UPLOAD_DIR)
    probe_name = f".probe_{uuid.uuid4().hex}.tmp"
    probe_path = os.path.join(upload_dir, probe_name)
    probe_bytes = b"LABOURLINK_STORAGE_PROBE"
    try:
        os.makedirs(upload_dir, exist_ok=True)
        with open(probe_path, 'wb') as f:
            f.write(probe_bytes)
        with open(probe_path, 'rb') as f:
            read_back = f.read()
        os.remove(probe_path)
        if read_back != probe_bytes:
            return {**st, 'ok': False, 'writable': False, 'error': 'Storage read/write verification mismatch.'}
        return {**st, 'ok': True, 'writable': True, 'error': None}
    except Exception as exc:
        try:
            if os.path.exists(probe_path):
                os.remove(probe_path)
        except Exception:
            pass
        return {**st, 'ok': False, 'writable': False, 'error': f"Private storage directory is not writable: {type(exc).__name__}"}
