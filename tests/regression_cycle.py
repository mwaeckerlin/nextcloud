#!/usr/bin/env python3
"""Durable initial, repair and final regression rounds for project adapters."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import tempfile
import time
import uuid


class Case:
    def __init__(self, identity, run, requires=(), definition='', restore=()):
        self.id = identity
        self.run = run
        self.requires = tuple(requires)
        self.restore = tuple(restore)
        self.definition = definition

    def record(self):
        return {'id': self.id, 'requires': self.requires, 'restore': self.restore,
                'definition': self.definition}


def write_atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            json.dump(value, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextlib.contextmanager
def exclusive(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('Another regression owns ' + str(path)) from error
        yield


class Cycle:
    def __init__(self, path, cases, source, environment, initial_full=True, stop_requested=None):
        self.path = Path(path)
        self.cases = list(cases)
        self.by_id = {case.id: case for case in self.cases}
        self.stop_requested = stop_requested or (lambda: False)
        self.stopped = False
        if not self.cases or len(self.by_id) != len(self.cases):
            raise ValueError('The inventory must be nonempty and have unique IDs')
        self.order = []
        active = set()

        def visit(identity):
            if identity not in self.by_id:
                raise ValueError('Unknown prerequisite: ' + identity)
            if identity in active:
                raise ValueError('Dependency cycle: ' + identity)
            if identity in self.order:
                return
            active.add(identity)
            case = self.by_id[identity]
            if any(item not in case.requires for item in case.restore):
                raise ValueError('Runtime prerequisites must also be success prerequisites')
            for dependency in case.requires:
                visit(dependency)
            active.remove(identity)
            self.order.append(identity)

        for case in self.cases:
            visit(case.id)
        inventory = [case.record() for case in self.cases]
        # Normalise tuples so the loaded JSON compares exactly with this inventory.
        inventory = json.loads(json.dumps(inventory))
        if self.path.exists():
            if self.path.stat().st_uid != os.getuid() or self.path.stat().st_mode & 0o022:
                raise ValueError('The result journal belongs to another user or permits external writes')
            self.state = json.loads(self.path.read_text())
            if self.state.get('uid', self.path.stat().st_uid) != os.getuid():
                raise ValueError('The result journal belongs to another user')
            self.state.setdefault('uid', self.path.stat().st_uid)
            previous_environment = self.state['environment']
            environment_changed = previous_environment != environment
            self.state.setdefault('environment_history', [])
            if environment_changed:
                self.state['environment_history'].append({
                    'environment': previous_environment,
                    'through_attempt': len(self.state['attempts']),
                    'phase': self.state['phase']})
                for observation in [*self.state['attempts'], *self.state['passed'].values(),
                                    *self.state['results'].values()]:
                    observation.setdefault('environment', previous_environment)
            old = {case['id']: case for case in self.state['inventory']}
            removed = set(old) - set(self.by_id)
            if removed:
                raise ValueError('Inventory lost test IDs: ' + ', '.join(sorted(removed)))
            self.state.setdefault('inventory_history', [])
            if self.state['inventory'] != inventory:
                self.state['inventory_history'].append({
                    'inventory': self.state['inventory'], 'environment': previous_environment,
                    'source': self.state['source'], 'through_attempt': len(self.state['attempts'])})
            changed = [case['id'] for case in inventory
                       if not self.same_record(old.get(case['id']), case, previous_environment)]
            if self.state['source'] != source or changed or environment_changed:
                self.state['phase'] = 'repair'
                self.state['results'] = {}
                for identity in changed:
                    self.state['passed'].pop(identity, None)
            self.state['source'] = source
            self.state['environment'] = environment
            self.state['inventory'] = inventory
        else:
            self.state = {'schema': 1, 'id': str(uuid.uuid4()), 'uid': os.getuid(),
                          'phase': 'final' if initial_full else 'initial',
                          'source': source, 'environment': environment,
                          'environment_history': [],
                          'inventory_history': [],
                          'inventory': inventory, 'passed': {}, 'results': {},
                          'running': None, 'attempts': [], 'round': 1}
        self.source = source
        self.environment = environment
        self.state['stopped'] = False

    @staticmethod
    def same_record(previous, current, environment):
        if previous == current:
            return True
        if not isinstance(previous, dict) or {key: value for key, value in previous.items() if key != 'definition'} != {
                key: value for key, value in current.items() if key != 'definition'}:
            return False
        try:
            bound = json.loads(current['definition'])
        except (TypeError, ValueError):
            return False
        if (not isinstance(bound, dict) or set(bound) != {'source', 'runtime'}
                or bound['source'] != previous.get('definition') or not isinstance(bound['runtime'], dict)):
            return False
        observed = {}
        for name, selection in bound['runtime'].items():
            if name not in environment or environment[name] is None:
                return False
            if name == 'images':
                available = environment[name]
                if not isinstance(selection, dict) or not isinstance(available, dict):
                    return False
                observed[name] = {}
                for image in selection:
                    identity = available.get(image)
                    if not isinstance(identity, str) or not identity:
                        return False
                    observed[name][image] = identity
            else:
                value = environment[name]
                if isinstance(value, dict) and (value.get('error') or 'sha256' in value and not value['sha256']):
                    return False
                observed[name] = value
        return observed == bound['runtime']

    def save(self):
        write_atomic(self.path, self.state)

    def selection(self, lower=None, upper=None):
        ids = [case.id for case in self.cases]

        def index(value, fallback):
            if value is None:
                return fallback
            if value in ids:
                return ids.index(value)
            if str(value).isdigit() and 1 <= int(value) <= len(ids):
                return int(value) - 1
            raise ValueError('Unknown test ID or position: ' + str(value))

        first, last = index(lower, 0), index(upper, len(ids) - 1)
        if first > last:
            raise ValueError('The inclusive range is reversed')
        selected = set(ids[first:last + 1])
        requested = set(selected)

        def include(identity):
            for dependency in self.by_id[identity].requires:
                selected.add(dependency)
                include(dependency)

        for identity in requested:
            include(identity)
        return selected, selected - requested

    def run(self, lower=None, upper=None, auto_final=True):
        selected, expanded = self.selection(lower, upper)
        partial = lower is not None or upper is not None
        self.state['selection'] = [identity for identity in self.order if identity in selected]
        self.state['expanded'] = sorted(expanded)
        phase = self.state['phase']
        if phase == 'done':
            return self.summary([], [], True, partial)
        known = self.state['results'] if phase == 'final' else self.state['passed']
        interrupted = self.state['running']
        self.state['running'] = None
        self.save()
        failed, blocked = [], []
        executed = set()

        def stopping():
            if not self.stopped and self.stop_requested():
                self.stopped = True
                self.state['stopped'] = True
                self.save()
                print('Stop acknowledged between cases; retained results can resume', flush=True)
            return self.stopped

        def execute(identity, reason=None):
            if stopping():
                return None
            case = self.by_id[identity]
            for dependency in case.restore:
                if dependency not in executed:
                    print('Reconstruct prerequisite: ' + dependency + ' for ' + identity, flush=True)
                    if not execute(dependency, 'runtime state required for ' + identity):
                        return None
            if stopping():
                return None
            self.state['running'] = identity
            self.save()
            start = time.time()
            print(f'{phase} [{self.order.index(identity) + 1}/{len(self.order)}] {identity}', flush=True)
            try:
                count, errors = case.run()
                errors = list(errors)
                if not count:
                    errors.append('Zero assertions executed')
            except Exception as error:
                count, errors = 0, [type(error).__name__ + ': ' + str(error)]
            record = {'id': identity, 'phase': phase, 'round': self.state['round'],
                      'source': self.source, 'environment': self.environment,
                      'started': start, 'seconds': time.time() - start,
                      'assertions': count, 'errors': errors, 'reason': reason,
                      'outcome': 'failed' if errors else 'passed'}
            self.state['attempts'].append(record)
            self.state['results'][identity] = record
            if not errors:
                self.state['passed'][identity] = record
            else:
                self.state['passed'].pop(identity, None)
            self.state['running'] = None
            self.save()
            executed.add(identity)
            for error in errors:
                print('FAILURE: ' + identity + ': ' + error, flush=True)
            return not errors

        # A checkpointed interrupted case is visited first when its success
        # prerequisites have evidence; otherwise topological order supplies them.
        order = list(self.order)
        if interrupted in selected and all(known.get(item, {}).get('outcome') == 'passed'
                                           for item in self.by_id[interrupted].requires):
            order.remove(interrupted)
            order.insert(0, interrupted)
        for identity in order:
            if stopping():
                break
            if identity not in selected or identity in executed:
                continue
            previous = known.get(identity)
            if previous and previous['outcome'] == 'passed':
                continue
            # Keep a failed attempt until the complete round has finished.
            # A range or crash must not retry it while independent cases wait.
            if self.state['results'].get(identity, {}).get('outcome') == 'failed':
                continue
            if any(not known.get(dep) or known[dep]['outcome'] != 'passed'
                   for dep in self.by_id[identity].requires):
                blocked.append(identity)
                continue
            outcome = execute(identity)
            if outcome is None:
                blocked.append(identity)
            elif not outcome:
                failed.append(identity)
        results = self.state['results']
        failed = [identity for identity in self.order
                  if results.get(identity, {}).get('outcome') == 'failed']
        blocked = set()
        unavailable = set(failed)
        for identity in self.order:
            if any(dependency in unavailable for dependency in self.by_id[identity].requires):
                unavailable.add(identity)
                if known.get(identity, {}).get('outcome') != 'passed':
                    blocked.add(identity)
        pending = [identity for identity in self.order if identity not in unavailable
                   and known.get(identity, {}).get('outcome') != 'passed']
        stopping()
        approved = phase == 'final' and not failed and not blocked and not pending and not self.stopped
        complete_round = not pending and not self.stopped
        if approved:
            self.state['phase'] = 'done'
        elif complete_round:
            all_passed = all(identity in self.state['passed'] for identity in self.order)
            self.state['phase'] = 'final' if all_passed else 'repair'
            self.state['results'] = {}
        if complete_round:
            self.state['round'] += 1
        self.save()
        if self.state['phase'] == 'final' and phase != 'final' and auto_final and not partial and not self.stopped:
            return self.run()
        return self.summary(failed, sorted(blocked), approved, partial)

    def summary(self, failed, blocked, approved, partial):
        passed = len(self.state['passed'])
        total = len(self.order)
        final_passed = sum(record['outcome'] == 'passed'
                           for record in self.state['results'].values())
        evidence = self.state['results'] if self.state['phase'] in ('final', 'done') else self.state['passed']
        pending = sum(identity not in set(failed + blocked)
                      and evidence.get(identity, {}).get('outcome') != 'passed'
                      for identity in self.order)
        interrupted = int(self.state['running'] is not None)
        return {'passed': passed, 'total': total, 'percent': round(100 * passed / total, 2),
                'selected': len(self.state.get('selection', [])),
                'selected_percent': round(100 * len(self.state.get('selection', [])) / total, 2),
                'failed_count': len(failed), 'failed_percent': round(100 * len(failed) / total, 2),
                'blocked_count': len(blocked), 'blocked_percent': round(100 * len(blocked) / total, 2),
                'pending_count': pending, 'pending_percent': round(100 * pending / total, 2),
                'interrupted': self.state['running'], 'interrupted_count': interrupted,
                'interrupted_percent': round(100 * interrupted / total, 2),
                'final_passed': final_passed if self.state['phase'] in ('final', 'done') else 0,
                'failed': failed, 'blocked': blocked, 'approved': approved,
                'stopped': self.stopped,
                'partial': partial, 'phase': self.state['phase'],
                'journal': str(self.path)}
