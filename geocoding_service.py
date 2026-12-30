import json
import math
import os
import re
import urllib.parse
import urllib.request

# Deterministic Indian pincode & locality reference centroids (no randomness).
# Used when external paid API keys (Google Maps / OpenCage / LocationIQ) are not configured.
KNOWN_PINCODES = {
    '500001': (17.3916, 78.4774, 'Abids / Nampally, Hyderabad'),
    '500003': (17.4399, 78.4983, 'Secunderabad'),
    '500016': (17.4447, 78.4664, 'Begumpet, Hyderabad'),
    '500018': (17.4566, 78.4426, 'Sanathnagar / Erragadda, Hyderabad'),
    '500032': (17.4401, 78.3489, 'Gachibowli, Hyderabad'),
    '500033': (17.4319, 78.4092, 'Jubilee Hills, Hyderabad'),
    '500034': (17.4156, 78.4347, 'Banjara Hills, Hyderabad'),
    '500038': (17.4435, 78.4446, 'SR Nagar, Hyderabad'),
    '500049': (17.4968, 78.3614, 'Miyapur, Hyderabad'),
    '500050': (17.4932, 78.3282, 'Chandanagar, Hyderabad'),
    '500072': (17.4948, 78.3996, 'Kukatpally / KPHB, Hyderabad'),
    '500074': (17.3457, 78.5522, 'LB Nagar, Hyderabad'),
    '500081': (17.4486, 78.3908, 'Madhapur / HITEC City, Hyderabad'),
    '500082': (17.4258, 78.4581, 'Somajiguda, Hyderabad'),
    '500084': (17.4622, 78.3568, 'Kondapur, Hyderabad'),
    '500090': (17.5169, 78.3879, 'Bachupally / Nizampet, Hyderabad'),
    '506001': (17.9784, 79.6001, 'Warangal'),
    '506002': (17.9689, 79.5941, 'Hanamkonda / Warangal'),
    '505001': (18.4386, 79.1288, 'Karimnagar'),
    '503001': (18.6725, 78.0941, 'Nizamabad'),
    '560001': (12.9716, 77.5946, 'Bengaluru Central'),
    '400001': (18.9388, 72.8354, 'Mumbai South'),
    '600001': (13.0827, 80.2707, 'Chennai Central'),
    '110001': (28.6315, 77.2167, 'New Delhi Central'),
    '411001': (18.5204, 73.8567, 'Pune Central'),
    '700001': (22.5726, 88.3639, 'Kolkata Central'),
}

KNOWN_LOCALITIES = [
    ('kukatpally', (17.4948, 78.3996, 'Kukatpally, Hyderabad')),
    ('kphb', (17.4933, 78.3914, 'KPHB Colony, Hyderabad')),
    ('jntu', (17.4933, 78.3914, 'JNTU Kukatpally, Hyderabad')),
    ('gachibowli', (17.4401, 78.3489, 'Gachibowli, Hyderabad')),
    ('madhapur', (17.4486, 78.3908, 'Madhapur, Hyderabad')),
    ('hitec', (17.4435, 78.3772, 'HITEC City, Hyderabad')),
    ('kondapur', (17.4622, 78.3568, 'Kondapur, Hyderabad')),
    ('miyapur', (17.4968, 78.3614, 'Miyapur, Hyderabad')),
    ('banjara hills', (17.4156, 78.4347, 'Banjara Hills, Hyderabad')),
    ('jubilee hills', (17.4319, 78.4092, 'Jubilee Hills, Hyderabad')),
    ('secunderabad', (17.4399, 78.4983, 'Secunderabad')),
    ('lb nagar', (17.3457, 78.5522, 'LB Nagar, Hyderabad')),
    ('begumpet', (17.4447, 78.4664, 'Begumpet, Hyderabad')),
    ('sr nagar', (17.4435, 78.4446, 'SR Nagar, Hyderabad')),
    ('ameerpet', (17.4375, 78.4483, 'Ameerpet, Hyderabad')),
    ('bachupally', (17.5449, 78.3677, 'Bachupally, Hyderabad')),
    ('nizampet', (17.5169, 78.3879, 'Nizampet, Hyderabad')),
    ('uppal', (17.4018, 78.5602, 'Uppal, Hyderabad')),
    ('warangal', (17.9689, 79.5941, 'Warangal')),
    ('karimnagar', (18.4386, 79.1288, 'Karimnagar')),
    ('nizamabad', (18.6725, 78.0941, 'Nizamabad')),
    ('khammam', (17.2473, 80.1514, 'Khammam')),
    ('hyderabad', (17.3850, 78.4867, 'Hyderabad')),
    ('bengaluru', (12.9716, 77.5946, 'Bengaluru')),
    ('bangalore', (12.9716, 77.5946, 'Bengaluru')),
    ('chennai', (13.0827, 80.2707, 'Chennai')),
    ('mumbai', (19.0760, 72.8777, 'Mumbai')),
    ('delhi', (28.6139, 77.2090, 'New Delhi')),
    ('pune', (18.5204, 73.8567, 'Pune')),
    ('kolkata', (22.5726, 88.3639, 'Kolkata')),
]


def is_valid_coordinates(lat, lng) -> bool:
    if lat is None or lng is None or lat == '' or lng == '':
        return False
    try:
        la = float(lat)
        lo = float(lng)
        return -90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0 and not (la == 0.0 and lo == 0.0)
    except (TypeError, ValueError):
        return False


def haversine_km(lat1, lon1, lat2, lon2):
    """Exact great-circle Haversine distance in kilometers, rounded to 1 decimal place."""
    if not (is_valid_coordinates(lat1, lon1) and is_valid_coordinates(lat2, lon2)):
        return None
    la1, lo1, la2, lo2 = map(float, (lat1, lon1, lat2, lon2))
    r_earth = 6371.0
    d_lat = math.radians(la2 - la1)
    d_lon = math.radians(lo2 - lo1)
    a = (
        math.sin(d_lat / 2.0) ** 2
        + math.cos(math.radians(la1)) * math.cos(math.radians(la2)) * (math.sin(d_lon / 2.0) ** 2)
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return round(r_earth * c, 1)


def parse_radius_km(val, default: float = 10.0) -> float:
    if val is None or val == '':
        return default
    if isinstance(val, (int, float)):
        return max(1.0, min(100.0, float(val)))
    m = re.search(r'(\d+(?:\.\d+)?)', str(val))
    if not m:
        return default
    return max(1.0, min(100.0, float(m.group(1))))


def _http_get_json(url: str, headers: dict = None, timeout: int = 6) -> dict:
    req = urllib.request.Request(url, headers=headers or {'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def _geocode_google(query: str, api_key: str) -> dict:
    qs = urllib.parse.urlencode({'address': query, 'components': 'country:IN', 'key': api_key})
    data = _http_get_json(f"https://maps.googleapis.com/maps/api/geocode/json?{qs}")
    if data.get('status') == 'OK' and data.get('results'):
        top = data['results'][0]
        loc = top['geometry']['location']
        return {
            'found': True,
            'latitude': round(float(loc['lat']), 6),
            'longitude': round(float(loc['lng']), 6),
            'provider': 'google_maps',
            'formatted_address': top.get('formatted_address', query),
        }
    return None


def _geocode_opencage(query: str, api_key: str) -> dict:
    qs = urllib.parse.urlencode({'q': query, 'countrycode': 'in', 'limit': 1, 'key': api_key})
    data = _http_get_json(f"https://api.opencagedata.com/geocode/v1/json?{qs}")
    if data.get('results'):
        top = data['results'][0]
        geom = top.get('geometry', {})
        if is_valid_coordinates(geom.get('lat'), geom.get('lng')):
            return {
                'found': True,
                'latitude': round(float(geom['lat']), 6),
                'longitude': round(float(geom['lng']), 6),
                'provider': 'opencage',
                'formatted_address': top.get('formatted', query),
            }
    return None


def _geocode_locationiq(query: str, api_key: str) -> dict:
    qs = urllib.parse.urlencode({'q': query, 'format': 'json', 'countrycodes': 'in', 'limit': 1, 'key': api_key})
    data = _http_get_json(f"https://us1.locationiq.com/v1/search?{qs}")
    if isinstance(data, list) and data:
        top = data[0]
        if is_valid_coordinates(top.get('lat'), top.get('lon')):
            return {
                'found': True,
                'latitude': round(float(top['lat']), 6),
                'longitude': round(float(top['lon']), 6),
                'provider': 'locationiq',
                'formatted_address': top.get('display_name', query),
            }
    return None


def _geocode_nominatim(query: str) -> dict:
    ua = os.environ.get('NOMINATIM_USER_AGENT', 'LabourLink-EmploymentMarketplace/1.0')
    qs = urllib.parse.urlencode({'q': query, 'format': 'json', 'countrycodes': 'in', 'limit': 1})
    data = _http_get_json(
        f"https://nominatim.openstreetmap.org/search?{qs}",
        headers={'User-Agent': ua, 'Accept': 'application/json'}
    )
    if isinstance(data, list) and data:
        top = data[0]
        if is_valid_coordinates(top.get('lat'), top.get('lon')):
            return {
                'found': True,
                'latitude': round(float(top['lat']), 6),
                'longitude': round(float(top['lon']), 6),
                'provider': 'nominatim',
                'formatted_address': top.get('display_name', query),
            }
    return None


def _geocode_reference_gazetteer(address: str = '', pincode: str = '', district: str = '', landmark: str = '') -> dict:
    pin_digits = ''.join(ch for ch in str(pincode or '') if ch.isdigit())
    if not pin_digits:
        m = re.search(r'\b([1-8]\d{5})\b', f"{address} {district} {landmark}")
        if m:
            pin_digits = m.group(1)

    if pin_digits in KNOWN_PINCODES:
        lat, lng, label = KNOWN_PINCODES[pin_digits]
        return {
            'found': True,
            'latitude': lat,
            'longitude': lng,
            'provider': 'gazetteer_pincode',
            'formatted_address': label,
        }

    combined = ' '.join(str(x or '').lower() for x in (address, landmark, district))
    for keyword, (lat, lng, label) in KNOWN_LOCALITIES:
        if keyword in combined:
            return {
                'found': True,
                'latitude': lat,
                'longitude': lng,
                'provider': 'gazetteer_locality',
                'formatted_address': label,
            }

    return {
        'found': False,
        'latitude': None,
        'longitude': None,
        'provider': 'none',
        'formatted_address': '',
    }


def get_geocoding_provider_status() -> dict:
    google_key = os.environ.get('GOOGLE_MAPS_API_KEY') or os.environ.get('GEOCODING_API_KEY') or ''
    opencage_key = os.environ.get('OPENCAGE_API_KEY') or ''
    locationiq_key = os.environ.get('LOCATIONIQ_API_KEY') or ''
    nominatim_on = os.environ.get('GEOCODING_NOMINATIM_ENABLED', '').strip().lower() in ('1', 'true', 'yes')
    return {
        'configured_mode': os.environ.get('GEOCODING_PROVIDER', 'auto').strip().lower() or 'auto',
        'google_maps': bool(google_key.strip()),
        'opencage': bool(opencage_key.strip()),
        'locationiq': bool(locationiq_key.strip()),
        'nominatim': nominatim_on,
        'gazetteer_fallback': True,
    }


def geocode_location(address: str = '', pincode: str = '', district: str = '', landmark: str = '') -> dict:
    """
    Resolves an address/pincode/district to real (latitude, longitude).
    Uses configured external geocoding providers (Google Maps / OpenCage / LocationIQ / Nominatim)
    with deterministic Indian locality/pincode reference fallback. Never generates random coordinates.
    """
    parts = [str(p or '').strip() for p in (address, landmark, district, pincode) if str(p or '').strip()]
    if not parts:
        return {'found': False, 'latitude': None, 'longitude': None, 'provider': 'none', 'formatted_address': ''}
    query = ', '.join(parts)
    mode = os.environ.get('GEOCODING_PROVIDER', 'auto').strip().lower() or 'auto'

    try:
        google_key = (os.environ.get('GOOGLE_MAPS_API_KEY') or os.environ.get('GEOCODING_API_KEY') or '').strip()
        if google_key and mode in ('auto', 'google', 'google_maps'):
            res = _geocode_google(query, google_key)
            if res:
                return res

        opencage_key = (os.environ.get('OPENCAGE_API_KEY') or '').strip()
        if opencage_key and mode in ('auto', 'opencage'):
            res = _geocode_opencage(query, opencage_key)
            if res:
                return res

        locationiq_key = (os.environ.get('LOCATIONIQ_API_KEY') or '').strip()
        if locationiq_key and mode in ('auto', 'locationiq'):
            res = _geocode_locationiq(query, locationiq_key)
            if res:
                return res

        nominatim_on = mode == 'nominatim' or os.environ.get('GEOCODING_NOMINATIM_ENABLED', '').strip().lower() in ('1', 'true', 'yes')
        if nominatim_on and mode in ('auto', 'nominatim'):
            res = _geocode_nominatim(query)
            if res:
                return res
    except Exception as exc:
        print(f"Geocoding external provider fallback ({mode}): {exc}")

    return _geocode_reference_gazetteer(address=address, pincode=pincode, district=district, landmark=landmark)
