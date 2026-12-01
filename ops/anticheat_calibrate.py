#!/usr/bin/env python3
"""Summarize calibration JSONL without third-party dependencies."""
import argparse
import json
import math
from collections import defaultdict
from pathlib import Path


def percentile(values, p):
    values = sorted(values)
    if not values:
        return None
    x = (len(values) - 1) * p
    lo, hi = math.floor(x), math.ceil(x)
    return values[lo] + (values[hi] - values[lo]) * (x - lo)


def main():
    parser = argparse.ArgumentParser(description='Calibración informativa de anti-cheat')
    parser.add_argument('directorio', type=Path)
    args = parser.parse_args()
    samples = defaultdict(lambda: defaultdict(list))
    laps = defaultdict(int)
    for path in sorted(args.directorio.glob('*.jsonl')):
        with path.open(encoding='utf-8') as f:
            for line in f:
                try:
                    row = json.loads(line)
                    driver, event, data = row['driver_key'], row['event'], row['data']
                    car = row.get('car') or 'desconocido'
                    if event == 'lap':
                        samples[('reloj', 'todos')][driver].append(abs(data['ratio'] - 1))
                        laps[driver] += 1
                    elif event == 'gear':
                        for gear in data.get('gears', []):
                            samples[('desarrollo', car)][driver].append(abs(gear['dev_pct']) / 100)
                    elif event == 'snap' and data.get('signal'):
                        for kind in ('jumps', 'freezes'):
                            samples[(kind, 'todos')][driver].append(data['signal'][kind])
                except (ValueError, KeyError, TypeError):
                    continue
    for metric, current in [('reloj', .015), ('desarrollo', .03), ('desarrollo', .015), ('jumps', 3), ('freezes', 3)]:
        groups = [(key, drivers) for key, drivers in samples.items() if key[0] == metric]
        if not groups:
            print(f'{metric} (actual {current}): sin datos')
        for (_, car), drivers in sorted(groups):
            # No clean-driver label exists: only drivers below the current threshold qualify.
            values = [max(v) for v in drivers.values() if v]
            clean = [v for v in values if v <= current]
            stats = ' '.join(f'p{int(p*100)}={percentile(values,p):.4g}' for p in (.5,.95,.99))
            proposal = max(current, percentile(clean, .995) * 1.5) if clean else None
            print(f'{metric} / {car} (actual {current}): {stats} máx={max(values):.4g}; pilotos={len(values)}, vueltas={sum(laps[d] for d in drivers)}; propuesta={proposal if proposal is not None else "sin pilotos limpios"}')


if __name__ == '__main__':
    main()
