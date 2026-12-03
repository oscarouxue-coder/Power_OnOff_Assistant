"""Exercise the production collector against Fakes and sample Windows process resources."""
import argparse
from dataclasses import replace
import gc
import json
from pathlib import Path
import socket
import statistics
import sys
import tempfile
import threading
import time

import psutil

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
from test_property_consistency import DUT1, DUT2, NIC, MAC_A, MAC_B, property_settings, write_fake_channels
from src.services.property_consistency_query import QueryBudget
from src.services.property_consistency_run import PropertyRun, PropertyRunSource


def run(seconds, sample_every, progress=None):
    process = psutil.Process()
    samples, calls, wakes = [], [0, 0], [[], []]
    lock = threading.Lock()
    inflight, peak_inflight = [0, 0], [0, 0]

    def query(index):
        def fake(_directory, _binding, _items, deadline, cancelled, _emit):
            with lock:
                calls[index] += 1
                number = calls[index]
                inflight[index] += 1
                peak_inflight[index] = max(peak_inflight[index], inflight[index])
            try:
                local, peer = socket.socketpair()
                with local, peer, QueryBudget(deadline, cancelled) as budget:
                    budget.watch(local)
                    end = time.monotonic() + (.045 if number % 17 == 0 else .004)
                    while time.monotonic() < end and not cancelled():
                        time.sleep(.001)
                return ({}, 'timeout', True) if number % 17 == 0 else (
                    {'lan_mac': MAC_B if number % 7 == 0 else MAC_A}, '', True)
            finally:
                with lock:
                    inflight[index] -= 1
        return fake

    def sample(start, runs=()):
        memory = process.memory_info()
        samples.append(dict(seconds=round(time.monotonic() - start, 3), threads=process.num_threads(),
            handles=process.num_handles() if hasattr(process, 'num_handles') else None,
            rss_bytes=memory.rss, private_bytes=getattr(memory, 'private', None), cpu=process.cpu_percent(),
            active_queries=sum(inflight), queue=[r.pending.qsize() for r in runs], calls=list(calls)))

    def phase(duration, collectors=(), trace=None):
        start = time.monotonic()
        next_tick, next_sample, next_cycle = start, start, start
        cycle = 0
        cancel_previous = None
        while time.monotonic() - start < duration:
            now = time.monotonic()
            if now >= next_tick:
                if trace is not None:
                    trace.append(now - next_tick)
                next_tick += .05
            if now >= next_cycle:
                if cancel_previous is not None:
                    cancel_previous()
                cycle += 1
                if collectors:
                    cancel_previous = collectors[0].power_window(1 if cycle % 2 else 2, cycle, .9,
                                                                ready_host='192.0.2.1')
                next_cycle += .20
            if collectors:
                collectors[1].poll_aging()
            if now >= next_sample:
                sample(start, collectors)
                if progress is not None and collectors and (
                        len(samples) == 1 or int((now - start) // 60) != int(samples[-2]['seconds'] // 60)):
                    progress.write_text(json.dumps(samples[-1], indent=2), encoding='utf-8')
                next_sample += sample_every
            time.sleep(.004)
        if cancel_previous is not None:
            cancel_previous()
        return cycle

    with tempfile.TemporaryDirectory(prefix='dutpilot-property-soak-') as directory:
        root = Path(directory)
        write_fake_channels(root)
        settings = property_settings()
        # Accelerate the Fake observation cadence without changing production defaults.
        settings['aging_interval_seconds'] = .18
        stop = threading.Event()
        source = PropertyRunSource('fake-power', 'simulated-power', root / 'power', ('adapter:lab-a',))
        sources = (source, replace(source, project_id='fake-aging', run_id='simulated-aging', history_dir=root / 'aging'))
        process.cpu_percent()
        def collectors(event, prefix):
            return [PropertyRun(replace(source, run_id=prefix + source.run_id), root, settings, (DUT1, DUT2),
                event, lambda _: None, inventory=lambda: [NIC], query=query(index))
                for index, source in enumerate(sources)]
        warm_stop = threading.Event()
        warm = collectors(warm_stop, 'warm-')
        try:
            phase(1., warm)
        finally:
            warm_stop.set()
            for collector in warm:
                collector.close()
        del warm, collector
        gc.collect()
        calls[:], peak_inflight[:] = [0, 0], [0, 0]
        samples.clear()
        before_rounds = phase(min(5., seconds), trace=wakes[0])
        baseline = samples[:]
        samples.clear()
        runs = collectors(stop, '')
        started = time.monotonic()
        try:
            rounds = phase(seconds, runs, wakes[1])
        finally:
            stop_started = time.monotonic()
            stop.set()
            for collector in runs:
                collector.close()
        elapsed = time.monotonic() - started
        stop_seconds = time.monotonic() - stop_started
        active_samples = samples[:]
        samples.clear()
        status = [collector.history.page(run=collector.source.run_id)['counts'] for collector in runs]
        queue_peaks = [max(row['queue'][i] for row in active_samples) for i in range(2)]
        drained = all(not collector.worker.is_alive() and collector.pending.empty() for collector in runs)
        retained_handles = process.num_handles() if hasattr(process, 'num_handles') else None
        del runs, collector
        gc.collect()
        phase(1.)
        after = samples[:]
        private = [row['private_bytes'] for row in active_samples if row['private_bytes'] is not None]
        span = max(private) - min(private) if private else None
        passed = (all(calls) and peak_inflight == [1, 1] and all(p <= 32 for p in queue_peaks)
                  and drained and (span is None or span <= 16 * 1024 * 1024)
                  and after[-1]['threads'] <= baseline[-1]['threads']
                  and (after[-1]['handles'] is None or after[-1]['handles'] <= baseline[-1]['handles'] + 3)
                  and all(result.get('PASS', 0) > 0 for result in status))
    def timing(trace):
        ordered = sorted(trace)
        return dict(samples=len(trace), p95_ms=round(ordered[int(len(ordered) * .95)] * 1000, 3),
                    max_ms=round(max(ordered) * 1000, 3))
    return dict(passed=passed, type='synthetic_only', requested_seconds=seconds, actual_seconds=elapsed,
        disabled_rounds=before_rounds, simulated_power_rounds=rounds, calls=calls, final_states=status,
        peak_inflight_per_project=peak_inflight, queue_peaks=queue_peaks, stop_seconds=stop_seconds,
        drained=drained, retained_handles_before_disposal=retained_handles, private_span_bytes=span,
        tick_lateness_disabled=timing(wakes[0]), tick_lateness_enabled=timing(wakes[1]),
        baseline=baseline, active=active_samples, after=after,
        rss_span_bytes=max(row['rss_bytes'] for row in active_samples) - min(row['rss_bytes'] for row in active_samples),
        average_cpu=statistics.mean(row['cpu'] for row in active_samples))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--seconds', type=float, default=3600)
    parser.add_argument('--sample-every', type=float, default=10)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--progress', type=Path)
    options = parser.parse_args()
    if options.seconds < 2 or options.sample_every <= 0:
        parser.error('positive sample interval and at least two seconds are required')
    report = run(options.seconds, options.sample_every, options.progress)
    options.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key not in ('baseline', 'active', 'after')}))
    sys.exit(0 if report['passed'] else 1)
