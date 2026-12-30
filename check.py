#!/usr/bin/env python3
"""Check both draft fixture corpora with lxml, without fetching resources.

Usage: python check.py PATH_TO_OFFICIAL_GPX_XSD [extra.gpx extra.orb ...]
The schema argument is local. Extra files are expected to be readable and valid.
The checker exercises the example corpus and its expected reader outcomes.
"""

import base64
import binascii
import math
import re
import sys
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from lxml import etree as ET

BASE = Path(__file__).resolve().parent
GPX = 'http://www.topografix.com/GPX/1/1'
IT = 'https://openroadbook.com/ns/itinerary/1'
RB = 'https://openroadbook.com/ns/roadbook/1'
SVG = 'http://www.w3.org/2000/svg'
DIGITS = re.compile(r'[0-9]+\Z')
DURATION = re.compile(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?\Z', re.ASCII)
DECIMAL = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)\Z')
SVG_NUMBER = r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?'
SVG_NUMBERS = re.compile(rf'{SVG_NUMBER}(?:(?:\s*,\s*|\s+){SVG_NUMBER})*', re.ASCII)
SVG_PATH = re.compile(r'[Mm][\t\n\r 0-9.,+eE\-MmZzLlHhVvCcSsQqTtAa]+')
SVG_COLORS = frozenset('none transparent black silver gray white maroon red purple fuchsia '
                       'green lime olive yellow navy blue teal aqua'.split())
SVG_GEOMETRY = {
    'svg': {'viewBox', 'width', 'height'},
    'g': set(),
    'path': {'d'},
    'rect': {'x', 'y', 'width', 'height', 'rx', 'ry'},
    'circle': {'cx', 'cy', 'r'},
    'ellipse': {'cx', 'cy', 'rx', 'ry'},
    'line': {'x1', 'y1', 'x2', 'y2'},
    'polyline': {'points'},
    'polygon': {'points'},
}
SVG_ENUMS = {'stroke-linecap': {'butt', 'round', 'square'},
             'stroke-linejoin': {'miter', 'round', 'bevel'},
             'fill-rule': {'nonzero', 'evenodd'}}
RASTER_SIGNATURES = {'image/png': b'\x89PNG\r\n\x1a\n', 'image/jpeg': b'\xff\xd8\xff'}


class LocalOnly(ET.Resolver):
    def resolve(self, url, public_id, context):
        raise ValueError('external resource access disabled')


def parser():
    result = ET.XMLParser(resolve_entities=False, load_dtd=False,
                          no_network=True, huge_tree=False)
    result.resolvers.add(LocalOnly())
    return result


def load(path):
    # Parsing bytes keeps the resolver closed even to local external resources.
    tree = ET.fromstring(Path(path).read_bytes(), parser()).getroottree()
    if tree.docinfo.doctype:
        raise ValueError('document type declarations are forbidden')
    return tree.getroot()


def tag(ns, name):
    return f'{{{ns}}}{name}'


def children(node, ns, name):
    return node.findall(tag(ns, name))


def elements(node):
    return [child for child in node if isinstance(child.tag, str)]


def direct_text(node):
    return (node.text or '') + ''.join(child.tail or '' for child in node)


def gpx_hosts(node):
    """Never interpret GPX-looking content inside an opaque extension."""
    yield node
    for child in node:
        if (isinstance(child.tag, str) and ET.QName(child).namespace == GPX
                and ET.QName(child).localname != 'extensions'):
            yield from gpx_hosts(child)


def number(value, lower, upper, upper_inclusive=True):
    if value is None or not DECIMAL.fullmatch(value):
        return False
    try:
        value = Decimal(value)
        return lower <= value and (value <= upper if upper_inclusive else value < upper)
    except InvalidOperation:
        return False


def elapsed(value):
    match = DURATION.fullmatch(value or '')
    if not match or not any(part is not None for part in match.groups()):
        return None
    return sum(int(part or 0) * unit for part, unit in zip(match.groups(), (3600, 60, 1)))


def nonempty(value):
    return value is not None and bool(value.strip())


def identifier(value):
    return nonempty(value) and not any(char.isspace() for char in value)


def svg_numbers(value):
    if not SVG_NUMBERS.fullmatch(value):
        return []
    numbers = [float(item) for item in re.split(r'[\s,]+', value)]
    return numbers if all(map(math.isfinite, numbers)) else []


def svg_attribute(name, value, element):
    value = value.strip()
    if name in {'fill', 'stroke'}:
        return value.lower() in SVG_COLORS or bool(re.fullmatch(r'#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})', value))
    if name in SVG_ENUMS:
        return value in SVG_ENUMS[name]
    if name in {'fill-opacity', 'stroke-opacity'} or (name == 'opacity' and element not in {'svg', 'g'}):
        values = svg_numbers(value)
        return len(values) == 1 and 0 <= values[0] <= 1
    if name == 'stroke-width':
        values = svg_numbers(value)
        return len(values) == 1 and values[0] >= 0
    if name not in SVG_GEOMETRY[element]:
        return False
    if name == 'd':
        return bool(SVG_PATH.fullmatch(value))
    values = svg_numbers(value)
    if name == 'viewBox':
        return len(values) == 4 and values[2] > 0 and values[3] > 0
    if name == 'points':
        minimum = 6 if element == 'polygon' else 4
        return len(values) >= minimum and len(values) % 2 == 0
    if name in {'width', 'height', 'r', 'rx', 'ry'}:
        return len(values) == 1 and values[0] >= 0
    return len(values) == 1


def safe_svg(root):
    if root.tag != tag(SVG, 'svg') or 'viewBox' not in root.attrib:
        return False
    for node in root.iter():
        if isinstance(node, ET._Comment):
            continue
        if not isinstance(node.tag, str):
            return False
        name = ET.QName(node)
        kind = name.localname
        if name.namespace != SVG or kind not in SVG_GEOMETRY or (kind == 'svg' and node is not root):
            return False
        if direct_text(node).strip() or (kind not in {'svg', 'g'} and elements(node)):
            return False
        if not all(svg_attribute(key, value, kind) for key, value in node.attrib.items()):
            return False
    return True


def image(node, check):
    check.optional(nonempty(node.get('alt')), 'invalid image alt')
    media_type = node.get('type')
    content = elements(node)
    check.structure(node, RB, set())
    if media_type == 'image/svg+xml':
        valid = len(content) == 1 and not direct_text(node).strip() and safe_svg(content[0])
        check.optional(valid, 'invalid inline SVG')
    elif media_type in RASTER_SIGNATURES:
        encoded = re.sub(r'[\t\n\r ]+', '', direct_text(node))
        try:
            data = base64.b64decode(encoded, validate=True)
            valid = not content and data.startswith(RASTER_SIGNATURES[media_type])
        except (ValueError, binascii.Error):
            valid = False
        check.optional(valid, 'invalid inline raster image')
    else:
        check.optional(False, 'invalid image type')


def note(node, ns, check):
    check.structure(node, ns, set())
    check.optional(not elements(node), 'markup in note')
    check.optional(node.get('format', 'plain') in {'plain', 'markdown'}, 'invalid note format')


def arrival(value):
    if value is None:
        return None
    if re.fullmatch(r'[0-9]{2}:[0-9]{2}', value):
        form = '%H:%M'
    elif re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}', value):
        form = '%Y-%m-%dT%H:%M'
    else:
        return None
    try:
        return datetime.strptime(value, form)
    except ValueError:
        return None


def metres(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    hav = math.sin((lat2-lat1)/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin((lon2-lon1)/2)**2
    return 6371008.8 * 2 * math.asin(min(1, math.sqrt(hav)))


class Check:
    def __init__(self):
        self.errors = []
        self.warnings = []
        self.strict = []

    def need(self, condition, message):
        if not condition:
            self.errors.append(message)

    def optional(self, condition, message):
        if not condition:
            self.warnings.append(message)

    def structure(self, node, ns, allowed, repeat=(), order=None):
        """Inspect understood children only. Unknown subtrees stay opaque."""
        counts = Counter()
        ranks = []
        known = RB_KNOWN if ns == RB else IT_KNOWN
        for child in node:
            if not isinstance(child.tag, str):
                continue
            qname = ET.QName(child)
            if qname.namespace != ns or qname.localname not in known:
                continue
            name = qname.localname
            self.need(name in allowed, f'misplaced {name}')
            counts[name] += 1
            if order and name in order:
                ranks.append(order.index(name))
        for name, count in counts.items():
            self.need(count <= 1 or name in repeat, f'repeated {name}')
        if order:
            self.need(ranks == sorted(ranks), 'known children out of order')
        return counts


METADATA = ('name', 'author', 'source', 'attribution', 'license')
INSTRUCTION = {'at', 'name', 'heading', 'road', 'location', 'note', 'tulip', 'symbol', 'image'}
RB_KNOWN = {'roadbook', 'metadata', 'instruction'} | set(METADATA) | INSTRUCTION
IT_KNOWN = {'itinerary', 'leg', 'waypoint', 'segment', 'name', 'road',
            'distance', 'duration', 'note'}


def roadbook(root, check):
    check.need(root.tag == tag(RB, 'roadbook'), 'unrecognized roadbook root')
    check.need(bool(re.fullmatch(r'1\.[0-9]+', root.get('version', ''))), 'unsupported version')
    counts = check.structure(root, RB, {'metadata', 'instruction'}, {'instruction'}, ['metadata', 'instruction'])
    check.need(counts['instruction'] > 0, 'no instructions')
    for metadata in children(root, RB, 'metadata'):
        check.structure(metadata, RB, set(METADATA), order=METADATA)
        for name in METADATA:
            for field in children(metadata, RB, name):
                check.need(not elements(field), 'markup in metadata text')
                check.optional(nonempty(direct_text(field)), f'empty metadata {name}')
    previous = {'distance': None, 'elapsed': None}
    for instruction in children(root, RB, 'instruction'):
        counts = check.structure(instruction, RB, INSTRUCTION, {'symbol', 'image'})
        check.need(counts['at'] == 1, 'instruction must have one at')
        for at in children(instruction, RB, 'at'):
            check.structure(at, RB, set())
            values = {'distance': None, 'elapsed': None}
            if DIGITS.fullmatch(at.get('distance', '')):
                values['distance'] = int(at.get('distance'))
            values['elapsed'] = elapsed(at.get('elapsed'))
            check.need(any(value is not None for value in values.values()), 'no valid progress reference')
            for name, value in values.items():
                if name in at.attrib:
                    check.optional(value is not None, f'invalid {name}')
                if value is not None:
                    check.need(previous[name] is None or value >= previous[name], f'decreasing {name}')
                    previous[name] = value
        for child in instruction:
            if not isinstance(child.tag, str) or ET.QName(child).namespace != RB:
                continue
            name = ET.QName(child).localname
            if name in {'heading', 'name', 'symbol'}:
                check.need(not elements(child), f'markup in {name}')
            if name == 'heading':
                check.optional(number(child.text, 0, 360, False), 'invalid heading')
            elif name == 'road':
                check.structure(child, RB, set())
                present = [key for key in ('current', 'next') if key in child.attrib]
                check.optional(bool(present), 'empty road')
                for key in present:
                    check.optional(nonempty(child.get(key)), f'invalid road {key}')
            elif name == 'location':
                check.structure(child, RB, set())
                coords = 'lat' in child.attrib or 'lon' in child.attrib
                valid_pair = number(child.get('lat'), -90, 90) and number(child.get('lon'), -180, 180)
                check.optional(not coords or valid_pair, 'invalid location coordinates')
                check.optional('name' not in child.attrib or nonempty(child.get('name')), 'invalid location name')
                check.optional(nonempty(child.get('name')) or valid_pair, 'empty location')
            elif name == 'note':
                note(child, RB, check)
            elif name in {'tulip', 'symbol'}:
                check.optional(identifier(child.get('ref')), f'invalid {name} reference')
                if name == 'tulip':
                    check.structure(child, RB, {'image'})
                    check.need(all(item.tag == tag(RB, 'image') for item in elements(child)), 'markup in tulip')
                    found_image = False
                    for item in child:
                        if item.tag == tag(RB, 'image'):
                            found_image = True
                            image(item, check)
                        if found_image:
                            check.need(not nonempty(item.tail), 'text after tulip image')
            elif name == 'image':
                image(child, check)


def itinerary(root, check, gpx_schema):
    check.need(gpx_schema.validate(root), 'invalid GPX envelope')
    containers = root.findall(f'{tag(GPX, "extensions")}/{tag(IT, "itinerary")}')
    check.need(len(containers) == 1, 'expected one recognized itinerary')
    # Walk GPX hosts, but never descend into unknown extension subtrees.
    allowed_hosts = {'itinerary': tag(GPX, 'gpx'), 'waypoint': tag(GPX, 'wpt'), 'segment': tag(GPX, 'trkseg')}
    hosts = list(gpx_hosts(root))
    for host in hosts:
        for extension in children(host, GPX, 'extensions'):
            for item in extension:
                if isinstance(item.tag, str) and ET.QName(item).namespace == IT and ET.QName(item).localname in IT_KNOWN:
                    check.need(allowed_hosts.get(ET.QName(item).localname) == host.tag, 'misplaced itinerary element')
    points, segments = {}, {}
    for host_name, marker_name, table in [('wpt', 'waypoint', points), ('trkseg', 'segment', segments)]:
        for host in (item for item in hosts if item.tag == tag(GPX, host_name)):
            markers = host.findall(f'{tag(GPX, "extensions")}/{tag(IT, marker_name)}')
            check.need(len(markers) <= 1, f'repeated {marker_name} marker')
            for marker in markers:
                check.structure(marker, IT, set())
                identity = marker.get('id')
                if identity is not None or marker_name == 'segment':
                    check.need(nonempty(identity), f'invalid {marker_name} identifier')
                    check.need(identity not in table, f'duplicate {marker_name} identifier')
                    table[identity] = host
                if marker_name == 'waypoint':
                    bounds = [marker.get(key) for key in ('earliest', 'latest')]
                    parsed = [arrival(value) for value in bounds]
                    for value, parsed_value in zip(bounds, parsed):
                        check.optional(value is None or parsed_value is not None, 'invalid arrival')
                    if all(parsed) and len(bounds[0]) == len(bounds[1]):
                        check.optional(parsed[0] <= parsed[1], 'reversed arrival window')
    for container in containers:
        check.need(bool(re.fullmatch(r'1\.[0-9]+', container.get('version', ''))), 'unsupported version')
        counts = check.structure(container, IT, {'leg'}, {'leg'})
        check.need(counts['leg'] > 0, 'no legs')
        for leg in children(container, IT, 'leg'):
            check.structure(leg, IT, {'name', 'road', 'distance', 'duration', 'note'}, {'road'})
            for detail in leg:
                if detail.tag == tag(IT, 'note'):
                    note(detail, IT, check)
                elif detail.tag in {tag(IT, name) for name in ('name', 'road', 'distance', 'duration')}:
                    check.need(not elements(detail), 'markup in leg detail')
            for key in ('from', 'to'):
                check.need(nonempty(leg.get(key)) and leg.get(key) in points, f'unresolved {key}')
            for detail in children(leg, IT, 'distance'):
                check.optional(bool(DIGITS.fullmatch(detail.text or '')), 'invalid distance')
            for detail in children(leg, IT, 'duration'):
                check.optional(elapsed(detail.text) is not None, 'invalid duration')
            if 'segment' not in leg.attrib:
                continue
            geometry = segments.get(leg.get('segment'))
            check.need(geometry is not None, 'unresolved segment')
            if geometry is None:
                continue
            track_points = children(geometry, GPX, 'trkpt')
            check.need(len(track_points) >= 2, 'short referenced segment')
            if len(track_points) < 2 or any(leg.get(key) not in points for key in ('from', 'to')):
                continue
            try:
                coordinates = lambda point: (float(point.get('lat')), float(point.get('lon')))
                start, end = [coordinates(points[leg.get(key)]) for key in ('from', 'to')]
                first, last = coordinates(track_points[0]), coordinates(track_points[-1])
                direct = metres(start, first) + metres(end, last)
                reverse = metres(start, last) + metres(end, first)
                check.optional(max(metres(start, first), metres(end, last)) <= 500, 'geometry endpoint mismatch over 500 m')
                check.optional(reverse >= direct or (reverse != 0 and reverse + 500 >= direct),
                               'reversed segment geometry')
            except (TypeError, ValueError):
                check.need(False, 'invalid geometry coordinates')


def validate(path, schemas, gpx_schema):
    check = Check()
    try:
        root = load(path)
        if root.tag == tag(RB, 'roadbook'):
            check.strict.append(schemas[RB].validate(root))
            roadbook(root, check)
        elif root.tag == tag(GPX, 'gpx'):
            itinerary(root, check, gpx_schema)
            for host in gpx_hosts(root):
                for extension in children(host, GPX, 'extensions'):
                    for item in extension:
                        if item.tag in {tag(IT, name) for name in ('itinerary', 'waypoint', 'segment')}:
                            check.strict.append(schemas[IT].validate(item))
        else:
            check.need(False, 'unrecognized document root')
    except (ET.XMLSyntaxError, ValueError, OSError) as exc:
        check.errors.append(str(exc).splitlines()[0])
    return check


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    try:
        gpx_schema = ET.XMLSchema(load(argv[0]))
        schemas = {ns: ET.XMLSchema(load(BASE / 'schemas' / filename)) for ns, filename in
                   [(RB, 'roadbook-1.0.xsd'), (IT, 'itinerary-1.0.xsd')]}
    except (ET.XMLSchemaParseError, ET.XMLSyntaxError, ValueError, OSError) as exc:
        print(f'Cannot load local schemas: {exc}')
        return 2
    failures = 0
    counts = Counter()
    fixtures = []
    for kind, suffix in [('roadbook', 'orb'), ('itinerary', 'gpx')]:
        for outcome in ('valid', 'warnings', 'invalid'):
            group = BASE / 'examples' / kind / outcome
            files = sorted(group.glob(f'*.{suffix}'))
            if not files:
                print(f'Missing fixtures in {group.relative_to(BASE)}')
                return 2
            fixtures.extend(files)
    for path in fixtures + [Path(arg) for arg in argv[1:]]:
        expected = path.parent.name if path in fixtures else 'valid'
        result = validate(path, schemas, gpx_schema)
        actual = 'invalid' if result.errors else 'warnings' if result.warnings else 'valid'
        later = 'later-minor' in path.stem
        strict_ok = bool(result.strict) and all(result.strict)
        ok = actual == expected
        if expected == 'valid':
            ok = ok and (not strict_ok if later else strict_ok)
        counts[expected] += 1
        if not ok:
            failures += 1
            label = path.relative_to(BASE).as_posix() if path.is_relative_to(BASE) else path.name
            print(f'FAIL {label}: expected {expected}, got {actual}, strict={strict_ok}')
            for message in result.errors + result.warnings:
                print(f'  {message}')
    print(f'Checked {len(fixtures)} fixtures and {len(argv)-1} extra files. '
          f'{dict(counts)}. {failures} failures.')
    return bool(failures)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
