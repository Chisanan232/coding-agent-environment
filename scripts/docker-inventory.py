#!/usr/bin/env python3
"""Read-only Docker Desktop inventory: who owns each image and volume, and what is safe to reclaim (SPE-217).

  docker-inventory.py report [--json]

Never removes anything. It prints what `docker system df -v` and `docker image ls --digests` already know, classified by
origin and attributed to a campaign by name, so an owner or the config session can act on exact lists:

  images   in-use         referenced by any container, running or stopped (never listed for removal)
           public-pulled  pulled from a public registry host (docker.io, mcr.microsoft.com, quay.io): re-pullable, the
                          only class with a removal line
           private-pulled pulled from any other registry (ghcr.io, *.pkg.dev, ...): re-pulling needs credentials or the
                          tag may be private, so it is reported only
           dangling       untagged: reported only (a QA record may still cite its id)
           local-build    no registry digest: built here, possibly irreproducible; reported with its owner

  volumes  attached       referenced by a container, running or stopped (database data of that container)
           anonymous      64-hex name, no container: its creator is gone, but it can still hold a database; a removal
                          needs a content audit first (see docs/RESOURCE-LIFECYCLE.md, "Docker Desktop storage")
           named          created on purpose (compose project or a cache): reported with its owner

Sizes are Docker's own, and image sizes share layers, so the per-class image total is an upper bound; the number that
counts is the measured change in `docker system df` and in host free space after the owner acts.
"""
import argparse
import json
import re
import subprocess
import sys

PUBLIC_REGISTRIES = frozenset({'docker.io', 'mcr.microsoft.com', 'quay.io'})
UNITS = {'B': 1, 'KB': 10 ** 3, 'MB': 10 ** 6, 'GB': 10 ** 9, 'TB': 10 ** 12}
ANON = re.compile(r'[0-9a-f]{64}')
# First match wins. Names are the only ownership signal Docker keeps; a miss is reported as 'unattributed', never guessed.
OWNERS = (
    (r'(?i)eridanus', 'Eridanus'),
    (r'(?i)horologium|horo-\d+', 'Horologium'),
    (r'(?i)fornax|fornx', 'Fornax'),
    (r'(?i)circinus', 'Circinus'),
    (r'(?i)libra', 'Libra'),
    (r'(?i)aa-|ai-agent-assembly|aasm', 'AASM'),
    (r'(?i)(^|[^a-z])la-|local-agent', 'Local Agent'),
    (r'(?i)nda-', 'NDA'),
)


def parse_size(text):
    match = re.fullmatch(r'\s*([0-9.]+)\s*([kKMGT]?B)\s*', str(text or ''))
    if not match:
        return 0
    return int(float(match.group(1)) * UNITS.get(match.group(2).upper(), 1))


def owner_of(*names):
    for name in names:
        for pattern, owner in OWNERS:
            if name and re.search(pattern, name):
                return owner
    return 'unattributed'


def registry_of(repository):
    host = repository.split('/', 1)[0]
    return host if ('.' in host or ':' in host) and '/' in repository else 'docker.io'


def classify_image(image, pulled):
    """(class, owner) for one `docker system df -v` image row; `pulled` is whether it has a registry digest."""
    repository, tag = image.get('Repository', ''), image.get('Tag', '')
    if str(image.get('Containers', '0')) not in ('0', 'N/A', ''):
        klass = 'in-use'
    elif repository in ('<none>', '') or tag == '<none>':
        klass = 'dangling'
    elif not pulled:
        klass = 'local-build'
    elif registry_of(repository) in PUBLIC_REGISTRIES:
        klass = 'public-pulled'
    else:
        klass = 'private-pulled'
    return klass, owner_of(repository)


def classify_volume(volume):
    name, labels = volume.get('Name', ''), volume.get('Labels') or ''
    if str(volume.get('Links', '0')) not in ('0', 'N/A', ''):
        klass = 'attached'
    elif ANON.fullmatch(name):
        klass = 'anonymous'
    else:
        klass = 'named'
    project = re.search(r'com\.docker\.compose\.project=([^,]+)', labels)
    return klass, owner_of(name, project.group(1) if project else '')


def build_report(df, digests):
    """df: parsed `docker system df -v --format json`; digests: {image id: True} for images with a registry digest."""
    report = {'images': {}, 'volumes': {}, 'removal_candidates': [], 'unattributed': []}
    for image in df.get('Images') or []:
        klass, owner = classify_image(image, bool(digests.get(image.get('ID'))))
        row = report['images'].setdefault(klass, {'count': 0, 'bytes_upper_bound': 0, 'owners': {}})
        row['count'] += 1
        row['bytes_upper_bound'] += parse_size(image.get('UniqueSize') or image.get('Size'))
        row['owners'][owner] = row['owners'].get(owner, 0) + 1
        ref = '%s:%s' % (image.get('Repository'), image.get('Tag'))
        if klass == 'public-pulled':
            report['removal_candidates'].append({'kind': 'image', 'ref': ref, 'bytes': parse_size(image.get('Size')),
                                                 'command': ['docker', 'rmi', ref]})
        if owner == 'unattributed' and klass in ('local-build', 'dangling'):
            report['unattributed'].append(ref)
    for volume in df.get('Volumes') or []:
        klass, owner = classify_volume(volume)
        row = report['volumes'].setdefault(klass, {'count': 0, 'bytes': 0, 'owners': {}})
        row['count'] += 1
        row['bytes'] += parse_size(volume.get('Size'))
        row['owners'][owner] = row['owners'].get(owner, 0) + 1
    return report


def collect(docker='docker'):
    def run(*args):
        result = subprocess.run([docker, *args], capture_output=True, text=True, timeout=180)
        if result.returncode != 0:
            raise SystemExit('docker %s failed: %s' % (' '.join(args[:2]), result.stderr.strip()[:200]))
        return result.stdout
    df = json.loads(run('system', 'df', '-v', '--format', 'json'))
    digests = {}
    for line in run('image', 'ls', '--digests', '--no-trunc', '--format', '{{json .}}').splitlines():
        row = json.loads(line)
        digests[row.get('ID')] = digests.get(row.get('ID'), False) or row.get('Digest') not in ('<none>', '', None)
    return df, digests


def render(report):
    lines = []
    for section in ('images', 'volumes'):
        lines.append(section)
        for klass, row in sorted(report[section].items()):
            size = row.get('bytes_upper_bound', row.get('bytes', 0))
            lines.append('  %-15s %4d  %7.2f GB%s  %s' % (klass, row['count'], size / 1e9,
                         ' (upper bound)' if section == 'images' else '',
                         ', '.join('%s %d' % kv for kv in sorted(row['owners'].items()))))
    lines.append('removal candidates (public, re-pullable, unused images only): %d' % len(report['removal_candidates']))
    for item in report['removal_candidates']:
        lines.append('  ' + ' '.join(item['command']))
    if report['unattributed']:
        lines.append('unattributed local builds / dangling (ask the creating session): %d' % len(report['unattributed']))
    lines.append('Volumes are never listed for removal: anonymous and named volumes need a content audit first.')
    return '\n'.join(lines)


def main(argv=None, collector=collect):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('command', choices=('report',))
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    df, digests = collector()
    report = build_report(df, digests)
    print(json.dumps(report, sort_keys=True, indent=1) if args.json else render(report))
    return 0


if __name__ == '__main__':
    sys.exit(main())
