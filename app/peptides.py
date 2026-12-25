"""Shared question and report vocabulary. No findings are parsed as product metadata."""

import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

SEED = json.loads(Path(__file__).with_name('peptides.json').read_text())
NUMBER = r'\d+(?:\.\d+)?'
UNIT = r'(?:mcg|mg|ug|g|iu)(?:\s*/\s*(?:ml|vial))?'
AMOUNT = re.compile(rf'({NUMBER})\s*({UNIT})\b')
BATCH = re.compile(r'\bgb (\d+)\b')
DATE = re.compile(r'\b(?:0?[1-9]|1[012])\s*/\s*(?:19|20)\d\d\b')
FORM = re.compile(
    r'\b(?:without dac|no dac|with dac|dac|acetate|sodium|amidate|amidated|n acetyl|arginate|hydrochloride|hcl|base)\b'
)
PACK = re.compile(r'\b(\d+)\s*(?:x(?=\s*\d)|vials?\b|pack\b)')
SUFFIX = re.compile(rf'^\s*(?:\d+\s*x\s*)?({NUMBER})\s*({UNIT})?(?:s\b)?(?![\w.]| */|\s*%|\s*x\s*\d)')
PREFIX = re.compile(rf'({NUMBER})\s*({UNIT})\s*$')


def norm(value):
    value = unicodedata.normalize('NFKC', value).casefold().replace('μ', 'u').replace('×', 'x')
    # Treat both pack orders alike before extracting nominal strength.
    value = re.sub(rf'({NUMBER}\s*{UNIT})\s*x\s*(\d+)\b', r' \2x\1', value)
    value = re.sub(r'(?<!\d)\.|\.(?!\d)', ' ', value)
    value = re.sub(r'[^\w./+]+|_', ' ', value)
    return ' '.join(re.sub(r'\b(?:gb|group\s*buy)\s*0*(\d+)\b', r'gb \1', value).split())


def contains(text, term):
    return f' {term} ' in f' {text} '


def amount(match):
    if not match:
        return ''
    value, unit = match.groups()
    unit = (unit or 'mg').replace(' ', '').replace('/vial', '')
    base, _, per = unit.partition('/')
    if base != 'iu':
        value = format(
            (
                Decimal(value) * {'g': 1000, 'mg': 1, 'ug': Decimal('.001'), 'mcg': Decimal('.001')}[base]
            ).normalize(),
            'f',
        )
        base = 'mg'
    return f'{value} {base}' + ('/ml' if per else '')


def compact(name):
    return norm(name).replace(' ', '')


def pattern(key):
    return r'\s*'.join(re.escape(t) for t in re.findall(r'[^\W\d]+|\d+|[./+]', key))


class Catalog:
    def __init__(self, local, aliases):
        self.products = dict(SEED['products'])
        self.overrides = local.get('records', {})
        self.names = defaultdict(list)
        self.codes = defaultdict(list)
        for name, spec in local.get('products', {}).items():
            self.products[name] = {**self.products.get(name, {}), **spec}
        for name, spec in self.products.items():
            for alias in [name, *spec.get('aliases', [])]:
                self.names[compact(alias)].append((name, '', ''))
            for brand in spec.get('brands', []):
                self.names[compact(brand)].append((name, brand, ''))
            for code in spec.get('codes', []):
                self.codes[compact(code)].append((name, '', ''))
        for rule in local.get('rules', []):
            target = self.codes if rule.get('code') else self.names
            target[compact(rule['alias'])].append((rule['name'], '', norm(rule.get('vendor', ''))))
        for line in aliases.splitlines():
            short, _, full = line.partition('=')
            if compact(short) and compact(full):
                self.names[compact(short)] = self.names.get(compact(full), [(full.strip(), '', '')])
                self.names.setdefault(compact(full), [(full.strip(), '', '')])
        self.scoped = {
            k for group in [self.names, self.codes] for k, rules in group.items() if any(v for _, _, v in rules)
        }
        self.vendors = {
            v for group in [self.names, self.codes] for rules in group.values() for _, _, v in rules if v
        }
        spellings = {
            compact(a): norm(a)
            for n, spec in self.products.items()
            for a in [n, *spec.get('aliases', []), *spec.get('brands', [])]
        }
        spellings.update({compact(rule['alias']): norm(rule['alias']) for rule in local.get('rules', [])})

        def alternatives(mapping):
            return (
                '|'.join(pattern(spellings.get(k, k)) for k in sorted(mapping, key=len, reverse=True) if k)
                or '(?!)'
            )

        self.regex = re.compile(
            r'(?<!\w)(?:('
            + alternatives(self.names)
            + r')(?=\b|\d)|('
            + alternatives(self.codes)
            + r')(?=\s*\d))'
        )
        self.version = hashlib.sha256(json.dumps([SEED, local, aliases], sort_keys=True).encode()).hexdigest()

    def parse(self, raw, vendor=''):
        text = norm(raw)
        hits = []
        for match in self.regex.finditer(text):
            tail = text[match.end() :]
            dose = SUFFIX.match(FORM.sub(' ', tail, count=1) if FORM.match(tail.lstrip()) else tail)
            if (
                dose
                and not dose[2]
                and (
                    re.match(r'(?:19|20)\d\d$', dose[1])
                    or re.match(r'\s*(?:pack|vials?)\b', tail[dose.end() :])
                )
            ):
                dose = None
            if match[2] and (not dose or re.search(r'\b(?:lot|batch|model|gb|id)\s*$', text[: match.start()])):
                continue
            if tail[:1].isdigit() and (not dose or match[0][-1].isdigit()):
                continue
            options = (self.names if match[1] else self.codes)[compact(match[0])]
            scope = norm(text + ' ' + vendor)
            specific = [o for o in options if o[2] and contains(scope, o[2])]
            options = specific or [o for o in options if not o[2]] or (options if not vendor else [])
            if not options:
                continue
            strength = amount(dose or PREFIX.search(text[: match.start()]))
            hits.append(
                dict(
                    names=sorted({o[0] for o in options}),
                    brand=options[0][1],
                    strength=strength,
                    span=match[0],
                    vendors=sorted({o[2] for o in options if o[2]}),
                )
            )
        form = FORM.search(text)
        pack = PACK.search(text)
        return dict(
            hits=hits,
            form={'without dac': 'no dac', 'with dac': 'dac', 'hcl': 'hydrochloride'}.get(form[0], form[0])
            if form
            else '',
            pack=pack[1] if pack else '',
        )

    def record(self, title, tags, key=None):
        confirmed = self.overrides.get(str(key))
        product = self.parse(confirmed or title, ' '.join(tags) or ' ')
        hits = product['hits']
        tag_names = {n for tag in tags for hit in self.parse(tag)['hits'] for n in hit['names']}
        names = {n for hit in hits for n in hit['names']}
        if (
            not hits
            and re.fullmatch(r'(?:test|result|report|public|certificate|lab|results|\d+| )+', norm(title))
            and len(tag_names) == 1
        ):
            names = tag_names
        components = {}
        if (
            len(names) > 1
            and re.search(r'\+|\b(?:blend|mix)\b', title, re.I)
            and all(len(h['names']) == 1 for h in hits)
        ):
            components = {h['names'][0]: h['strength'] for h in hits}
            name = ' + '.join(sorted(names))
        else:
            name = next(iter(names)) if len(names) == 1 else ''
            components = self.products.get(name, {}).get('components', {})
        strengths = {h['strength'] for h in hits if h['strength']}
        if not name or (not components and len(strengths) > 1):
            name = ''
            status = 'ambiguous' if names or tag_names else 'unknown'
        else:
            status = 'conflicting' if tag_names - {name} - set(components) else 'resolved'
        return dict(
            name=name,
            status=status,
            components=components,
            form=product['form'],
            pack=product['pack'],
            strength=next(iter(strengths)) if len(strengths) == 1 and len(names) == 1 else '',
            brand=hits[0]['brand'] if hits else '',
        )


@lru_cache(maxsize=8)
def catalog(data='', aliases=''):
    return Catalog(json.loads(data or '{}'), aliases or '')


def configured(config):
    return catalog(config.get('qa_catalog'), config.get('qa_aliases'))
