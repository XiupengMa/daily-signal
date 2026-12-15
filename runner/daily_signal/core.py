"""Deterministic policies, dates, and persistent conservative cost accounting."""
import datetime as dt
import hashlib
import json
import math
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo('America/Los_Angeles')
LANGUAGES = ('en', 'zh')

def window(day):
    day = dt.date.fromisoformat(day)
    return (dt.datetime.combine(day, dt.time(), TZ), dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), TZ))

def dates(now=None):
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(TZ)
    return now.date().isoformat(), (now.date() - dt.timedelta(days=1)).isoformat()

def scheduled_due(now=None):
    """Admit the Pacific morning window from the UTC schedule in either season."""
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(TZ)
    return 8 <= now.hour < 12


def save(path, value):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)

def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

def engagement(points, comments):
    return min(100, 15 * math.log1p(max(0, comments)) + 5 * math.log1p(max(0, points)))

def score(importance, points, comments):
    return round(.70 * importance + .30 * engagement(points, comments), 2)

def units(text, lang):
    return len(re.findall(r'[\u3400-\u9fff]|[A-Za-z0-9]+', text)) if lang == 'zh' else len(text.split())

class BudgetExceeded(RuntimeError):
    pass

class Budget:
    """Reserve the full possible request charge BEFORE sending. Unknown outcomes stay charged.
    A successful response replaces the reservation with metered usage. Unknown charges stay reserved.
    API ceiling $5.00 per day; hosting is separate (provider bills remain authoritative).
    """
    def __init__(self, path, limit=5.00):
        self.path = Path(path); self.limit = min(float(limit), 5.00)
        self.entries = json.loads(self.path.read_text()) if self.path.exists() else []
        self.before_request = None
    @property
    def spent(self): return sum(e['usd'] for e in self.entries)
    def reserve(self, label, usd):
        if not math.isfinite(usd) or usd < 0:
            raise ValueError('Invalid request reservation')
        if self.spent + usd > self.limit:
            raise BudgetExceeded(f'Daily API budget exhausted: ${self.spent:.3f} + ${usd:.3f} > ${self.limit:.2f}')
        if self.before_request:
            self.before_request(self.spent, usd)
        self.entries.append({'label': label, 'usd': usd, 'state': 'reserved'})
        save(self.path, self.entries); return len(self.entries)-1
    def settle(self, index, usd):
        if not math.isfinite(usd) or usd < 0 or usd > self.entries[index]['usd'] + .00000001:
            self.entries[index].update(usd=usd, state='pricing-mismatch'); save(self.path, self.entries)
            raise RuntimeError('Metered charge exceeded reservation; pricing configuration needs review')
        self.entries[index].update(usd=usd, state='metered'); save(self.path, self.entries)
