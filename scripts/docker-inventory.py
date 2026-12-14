#!/usr/bin/env python3
"""Read-only Docker Desktop inventory: who owns each image and volume, and what is safe to reclaim (SPE-217).

  docker-inventory.py report [--json]

Never removes anything. It prints what `docker system df -v` and `docker image ls --digests` already know, classified by
origin and attributed to a campaign by name, so an owner or the config session can act on exact lists:

  images   in-use         referenced by any container, running or stopped, or whose container count is unknown (never
                          listed for removal)
           public-pulled  pulled, and named in PUBLIC_NAMESPACES (Docker official images, mcr.microsoft.com, a few
                          well-known quay.io organisations): re-pullable, the only class with a removal line
           other-pulled   pulled from anywhere else (another Docker Hub organisation, ghcr.io, *.pkg.dev, localhost, ...):
                          re-pulling needs credentials or the tag may be private or moved, so it is reported only
           dangling       untagged: reported only (a QA record may still cite its id)
           local-build    no registry digest: built here, possibly irreproducible; reported with its owner

  volumes  attached       referenced by a container, running or stopped (database data of that container)
           anonymous      64-hex name, no container: its creator is gone, but it can still hold a database; a removal
                          needs a content audit first (see docs/RESOURCE-LIFECYCLE.md, "Docker Desktop storage")
           named          created on purpose (compose project or a cache): reported with its owner

Sizes are Docker's own full image sizes; images share layers, so the per-class image total is an upper bound on what removal
frees. The number that counts is the measured change in `docker system df` and in host free space after the owner acts.
"""
import argparse
import json
import re
import shlex
import subprocess
import sys

# Repository prefixes (after normalising a bare name to docker.io/library/...) that are public and re-pullable. A Docker Hub
# organisation, ghcr.io or a private registry is deliberately absent: a private repo or a moved tag cannot be re-pulled.
PUBLIC_NAMESPACES = ('docker.io/library/', 'mcr.microsoft.com/', 'quay.io/pypa/', 'quay.io/keycloak/')
# Docker's reference grammar for repository:tag (optional host:port, lowercase path components, a tag that cannot start with '-'),
# so a crafted name cannot smuggle an option or a second command into the line an operator may copy.
REF_OK = re.compile(r'(?:[a-z0-9.-]+:\d+/)?(?:[a-z0-9]+(?:[._-][a-z0-9]+)*/)*[a-z0-9]+(?:[._-][a-z0-9]+)*:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}')
UNITS = {'B': 1, 'KB': 10 ** 3, 'MB': 10 ** 6, 'GB': 10 ** 9, 'TB': 10 ** 12}
SIZE = re.compile(r'\s*(\d+(?:\.\d+)?)\s*([kKMGT]?B)\s*')
ANON = re.compile(r'[0-9a-f]{64}')
# First match wins. Names are the only ownership signal Docker keeps; a miss is reported as 'unattributed', never guessed.
OWNERS = (
    (r'(?i)(?<![a-z])eridanus', 'Eridanus'),
    (r'(?i)(?<![a-z])(horologium|horo-\d+)', 'Horologium'),
    (r'(?i)(?<![a-z])(fornax|fornx)', 'Fornax'),
    (r'(?i)(?<![a-z])circinus', 'Circinus'),
    (r'(?i)(?<![a-z])libra', 'Libra'),
    (r'(?i)(?<![a-z])(aa-|aasm)|ai-agent-assembly', 'AASM'),
    (r'(?i)(?<![a-z])(la-|local-agent)', 'Local Agent'),
    (r'(?i)(?<![a-z])nda-', 'NDA'),
)


def parse_size(text):
    match = SIZE.fullmatch(str(text or ''))
    return int(float(match.group(1)) * UNITS[match.group(2).upper()]) if match else 0


def owner_of(*names):
    for name in names:
        for pattern, owner in OWNERS:
            if name and re.search(pattern, name):
                return owner
    return 'unattributed'


def normalised(repository):
    """docker.io/library/x for a bare name, docker.io/org/x for `org/x`, host/... when the first part is a registry host."""
    first = repository.split('/', 1)[0]
    if '/' in repository and ('.' in first or ':' in first or first == 'localhost'):
        return repository
    return 'docker.io/' + (repository if '/' in repository else 'library/' + repository)


def count_is_zero(value):
    """True only when Docker reported an explicit zero. 'N/A', empty or a missing field is unknown, and unknown is in use."""
    return str(value).strip() == '0'


def classify_image(image, pulled):
    """(class, owner) for one `docker system df -v` image row; `pulled` is whether this repository:tag has a registry digest."""
    repository, tag = image.get('Repository', ''), image.get('Tag', '')
    if not count_is_zero(image.get('Containers')):
        klass = 'in-use'
    elif repository in ('<none>', '') or tag == '<none>':
        klass = 'dangling'
    elif not pulled:
        klass = 'local-build'
    elif normalised(repository).startswith(PUBLIC_NAMESPACES):
        klass = 'public-pulled'
    else:
        klass = 'other-pulled'
    return klass, owner_of(repository)


def classify_volume(volume):
    name, labels = volume.get('Name', ''), volume.get('Labels') or ''
    if not count_is_zero(volume.get('Links')):
        klass = 'attached'
    elif ANON.fullmatch(name):
        klass = 'anonymous'
    else:
        klass = 'named'
    project = re.search(r'com\.docker\.compose\.project=([^,]+)', labels)
    return klass, owner_of(name, project.group(1) if project else '')


def build_report(df, digests):
    """df: parsed `docker system df -v --format json`; digests: {(repository, tag): True} for rows with a registry digest."""
    report = {'images': {}, 'volumes': {}, 'removal_candidates': [], 'unattributed': []}
    for image in df.get('Images') or []:
        klass, owner = classify_image(image, bool(digests.get((image.get('Repository'), image.get('Tag')))))
        row = report['images'].setdefault(klass, {'count': 0, 'bytes_upper_bound': 0, 'owners': {}})
        row['count'] += 1
        row['bytes_upper_bound'] += parse_size(image.get('Size'))
        row['owners'][owner] = row['owners'].get(owner, 0) + 1
        ref = '%s:%s' % (image.get('Repository'), image.get('Tag'))
        if klass == 'public-pulled' and REF_OK.fullmatch(ref) and ref.isascii():
            report['removal_candidates'].append({'kind': 'image', 'ref': ref, 'bytes': parse_size(image.get('Size')),
                                                 'command': ['docker', 'rmi', '--', ref]})
        if owner == 'unattributed' and klass in ('local-build', 'dangling'):
            report['unattributed'].append(ref)
    for volume in df.get('Volumes') or []:
        klass, owner = classify_volume(volume)
        row = report['volumes'].setdefault(klass, {'count': 0, 'bytes': 0, 'owners': {}})
        row['count'] += 1
        row['bytes'] += parse_size(volume.get('Size'))
        row['owners'][owner] = row['owners'].get(owner, 0) + 1
    return report


READ_ONLY_COMMANDS = (('system', 'df', '-v', '--format', 'json'),
                      ('image', 'ls', '--digests', '--no-trunc', '--format', '{{json .}}'))


def collect(docker='docker'):
    def run(*args):
        try:
            result = subprocess.run([docker, *args], capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.SubprocessError) as error:
            raise SystemExit('docker %s could not run: %s' % (' '.join(args[:2]), type(error).__name__))
        if result.returncode != 0:
            raise SystemExit('docker %s failed: %s' % (' '.join(args[:2]), result.stderr.strip()[:200]))
        return result.stdout
    try:
        df = json.loads(run(*READ_ONLY_COMMANDS[0]))
        digests = {}
        for line in run(*READ_ONLY_COMMANDS[1]).splitlines():
            row = json.loads(line)
            key = (row.get('Repository'), row.get('Tag'))
            digests[key] = digests.get(key, False) or row.get('Digest') not in ('<none>', '', None)
    except ValueError:
        raise SystemExit('docker returned output that is not JSON')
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
    lines.append('removal candidates (public namespaces only, re-pullable, unused): %d' % len(report['removal_candidates']))
    for item in report['removal_candidates']:
        lines.append('  ' + shlex.join(item['command']))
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
