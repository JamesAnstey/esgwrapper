#!/usr/bin/env python
'''
Create or add to a json file that tracks validation history of variables.
'''

import argparse
import json

from collections import OrderedDict
from datetime import datetime
from pathlib import Path

def parse_args():
    parser = argparse.ArgumentParser(
        description='Create or add to a json file that tracks validation history of variables'
    )

    parser.add_argument('validation_status', type=str,
                        help='json file created by get_validation_status.py')

    parser.add_argument('-o', '--output', type=str, default='validation_history.json',
                        help='output file, default: %(default)s')

    return parser.parse_args()


def main():
    args = parse_args()

    # Load current validation status file
    with open(args.validation_status) as f:
        d = json.load(f)
        vars_by_model = d['model']
        Header = d['Header']
        del d

    # Load existing history file, if there is one
    outfile = Path(args.output)
    if outfile.is_file():
        with open(args.output) as f:
            vars_history_by_model = json.load(f)
    else:
        vars_history_by_model = OrderedDict()

    for model in vars_by_model:
        vars = vars_by_model[model]
        if model not in vars_history_by_model:
            vars_history_by_model[model] = OrderedDict()
        vars_history = vars_history_by_model[model]
        for var_name, var_info in vars.items():
            if var_name not in vars_history:
                vars_history[var_name] = []
            var_hist = vars_history[var_name]
            # Record version info for this variable from the current validation status file
            version_info = OrderedDict({
                'version': var_info['version'],
                'aggregate_status': var_info['aggregate_status'],
                'provenance file': Header['models'][model]['provenance file'],
                'provenance file timestamp': Header['models'][model]['provenance file timestamp'],
            })
            if version_info not in var_hist:
                var_hist.append(version_info)

            if len(var_hist) > 1:
                # Sort history by provenance file timestamp
                time_fmt = '%d %b %Y %H:%M:%S UTC'
                ver_dates = []
                # breakpoint()
                for version_info in var_hist:
                    dt = datetime.strptime(version_info['provenance file timestamp'], time_fmt)
                    ver_dates.append((dt, version_info))
                ver_dates.sort()
                vars_history[var_name] = [t[1] for t in ver_dates]


    with open(outfile, 'w') as f:
        json.dump(vars_history_by_model, f, indent=4)
        print(f'Wrote {outfile}')


if __name__ == '__main__':
    main()
