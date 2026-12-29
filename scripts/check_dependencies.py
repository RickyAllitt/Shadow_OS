#!/usr/bin/env python3
"""
Is it safe to update? For every pinned package: known vulnerabilities AND known malware for the version
in use and for each newer one (osv.dev, which includes the OpenSSF malicious-packages list), and how old
each release is. Only reads public databases; installs nothing. Needs no packages itself.

    python3 scripts/check_dependencies.py

Hijacked releases are usually found and removed within days, so only versions out for MIN_AGE_DAYS are
suggested, unless the version in use has a known problem.
"""
import concurrent.futures
import json
import pathlib
import re
import sys
import urllib.request
from datetime import datetime, timezone

MIN_AGE_DAYS = 14
ROOT = pathlib.Path(__file__).resolve().parent.parent


def fetch(url, body=None):
    request = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                     headers={'Content-Type': 'application/json', 'User-Agent': 'dependency-check/1.0'})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def problems(name, version):
    found = fetch('https://api.osv.dev/v1/query', {'version': version, 'package': {'name': name, 'ecosystem': 'PyPI'}})
    return [f"{v['id']} {v.get('summary', '')}"[:90] for v in found.get('vulns', [])]


def number(version):
    return [int(n) for n in re.findall(r'\d+', version)]


def check(pin):
    name, version = pin
    now, newer = datetime.now(timezone.utc), []
    for candidate, files in fetch(f'https://pypi.org/pypi/{name}/json')['releases'].items():
        if re.fullmatch(r'[\d.]+', candidate) and number(candidate) > number(version) and any(not f['yanked'] for f in files):
            released = min(datetime.fromisoformat(f['upload_time_iso_8601'].replace('Z', '+00:00')) for f in files)
            newer.append((candidate, (now - released).days))
    newer.sort(key=lambda release: number(release[0]))
    return name, version, problems(name, version), [(v, age, problems(name, v)) for v, age in newer]


def main():
    pins = {}
    for path in ('requirements.txt', 'requirements-dev.txt'):
        pins.update(re.findall(r'^([a-z0-9._-]+)==([\w.]+)', (ROOT / path).read_text(), re.M))
    # A check that can't fail proves nothing: this release is known malware
    if not any(p.startswith('MAL-') for p in problems('pymilvus', '3.0.6')):
        sys.exit('The advisory database did not recognise a known malicious package: do not rely on this check today.')
    with concurrent.futures.ThreadPoolExecutor(12) as pool:
        results = list(pool.map(check, sorted(pins.items())))
    affected = 0
    for name, version, current, newer in results:
        for problem in current:
            affected += 1
            print(f'PROBLEM  {name} {version}: {problem}')
        clean = [(v, age) for v, age, bad in newer if not bad]
        ready = [release for release in clean if current or release[1] >= MIN_AGE_DAYS]
        if ready:
            print(f'update   {name} {version} -> {ready[-1][0]} (out for {ready[-1][1]} days, nothing known against it)')
        elif clean:
            print(f'wait     {name} {version} -> {clean[-1][0]} (only {clean[-1][1]} days old)')
        for v, _, bad in newer:
            if bad:
                print(f'AVOID    {name} {v}: {bad[0]}')
    print(f'{len(results)} packages checked, {affected} known problem(s) in the versions in use.')
    return 1 if affected else 0


if __name__ == '__main__':
    sys.exit(main())
