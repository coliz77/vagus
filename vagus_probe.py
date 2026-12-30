"""One-shot read-only diagnostic CLI. The default output is JSON on stdout."""
import argparse
import json
import sys
import time


def main(argv=None):
    parser = argparse.ArgumentParser(prog='vagus-probe', description=__doc__)
    parser.add_argument('--basic', action='store_true',
                        help='Only query Windows firmware, PnP and HID metadata. Never open the driver.')
    parser.add_argument('--output', metavar='NEW.json',
                        help='Explicitly save a new UTF-8 JSON file instead of stdout. Never overwrite.')
    args = parser.parse_args(argv)
    start = time.perf_counter()
    try:
        from probe_intel import collect
        report = collect(basic=args.basic)
    except Exception as exc:
        # Do not leak paths or device identifiers through exception text.
        print(json.dumps({'probe': 'vagus-probe', 'error': type(exc).__name__}))
        return 1
    report['elapsed_ms'] = round((time.perf_counter() - start) * 1000)
    text = json.dumps(report, ensure_ascii=True, allow_nan=False, indent=2)
    if args.output:
        try:
            with open(args.output, 'x', encoding='utf-8', newline='\n') as stream:
                stream.write(text + '\n')
        except OSError as exc:
            print(json.dumps({'error': 'output_failed', 'reason': type(exc).__name__}), file=sys.stderr)
            return 1
    else:
        print(text)
    return 0


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    raise SystemExit(main())
