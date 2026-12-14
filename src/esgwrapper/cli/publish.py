#!/usr/bin/env python3
'''
Wrapper around ESGF publishing software (https://esg-publisher.readthedocs.io/en/main/index.html).

Use to publish CCCma datasets to ESGF.
'''

import argparse
import json
import logging
import os
import requests
import shutil
import sys
import time

from collections import OrderedDict
from datetime import datetime, UTC
from pathlib import Path
from pystac_client import Client
from textwrap import dedent

from esgwrapper import (CONFIG_FILES_DIR, DEFAULT_DATASETS_CONFIG_FILE,
                        DEFAULT_DATASETS_FILE, DEFAULT_INVENTORY_FILE,
                        STAC_COLLECTION)
from esgwrapper.utils.commands import (check_env, exec_cmds, log_cmds)
from esgwrapper.utils.esgfsearch import search, show_params, parse_file_size_str, file_size_str
from esgwrapper.utils.log_config import init_logging
from esgwrapper.utils.tools import (load_config_file, init_filter,
                                    find_datasets, get_unique_param_values, match_params,
                                    check_a4d_validation_status,
                                    data_request_checks, get_dreq_validation_file,
                                    cmip7_compound_name_without_realm,
                                    cmip6_compound_name,
                                    backup_file, check_mapfile)


DATE_FORMAT = '%d %b %Y, %H:%M:%S UTC'
QC_REPORTS_DIR = 'ccreport'
VALIDATION_FILE = CONFIG_FILES_DIR / 'validation_info' / 'validation_status.json'
PUBLISHING_ACTIONS = OrderedDict({
    # Define different publishing actions as input flags
    'inventory': {
        'short': '-i',
        'help': f'inventory datasets and write info on them to json file (default: {DEFAULT_INVENTORY_FILE})'
    },
    'datasets': {
        'short': '-d',
        'help': f'from inventory find datasets to publish and write info on them to json file (default: {DEFAULT_DATASETS_FILE})'
    },
    'mapfile': {
        'short': '-m',
        'help': 'generate mapfiles'
    },
    'publish': {
        'short': '-p',
        'help': 'publish to ESGF'
    },
})


def parse_args():

    parser = argparse.ArgumentParser(
        description='Publish CCCma datasets to ESGF'
        )

    parser.add_argument('-c', '--config', type=str, default=DEFAULT_DATASETS_CONFIG_FILE,
                        help='name of config file containing datasets to publish, default: %(default)s')

    for action, d in PUBLISHING_ACTIONS.items():
        parser.add_argument(d['short'], f'--{action}', action='store_true', default=False, help=d['help'])

    parser.add_argument('-dry', '--dry-run', action='store_true', default=False,
                        help='show commands but don\'t execute them')

    parser.add_argument('-mc', '--mapfile-clobber', action='store_true', default=False,
                        help='overwrite mapfile if it already exists')

    parser.add_argument('-max', '--max-size', type=str,
                        help='maximum size of dataset to retain, examples: "1 GB", 1GB, 1G')
    parser.add_argument('-min', '--min-size', type=str,
                        help='minimum size of dataset to retain, examples: "1 GB", 1GB, 1G')
    parser.add_argument('-nxr', '--no-xarray', action='store_true', default=False,
                        help='use --no-xarray argument to esgpublish (prevents failure on large datasets)')

    parser.add_argument('-if', '--inventory-file', type=str, default=DEFAULT_INVENTORY_FILE,
                        help='name of inventory output json file')
    parser.add_argument('-df', '--datasets-file', type=str, default=DEFAULT_DATASETS_FILE,
                        help='name of datasets output json file')

    parser.add_argument('-nesgf', '--no-esgf-search', action='store_true', default=False,
                        help='turn off ESGF search that checks whether datasets are already published')
    parser.add_argument('-ndreq', '--no-data-request', action='store_true', default=False,
                        help='turn off filtering based on the data request')
    parser.add_argument('-nval', '--no-validation', action='store_true', default=False,
                        help='turn off checking of validation list (Stamp of Approval) - use with caution!')
    parser.add_argument('-vars', '--variables', type=str,
                        help='for -d, json file listing compound names of variables to keep' +
                        ' (applied before all other filtering options)')
    parser.add_argument('-core', '--BCVs', action='store_true', default=False,
                        help='shorthand for applying the -vars option with the list of BCVs' +
                        ' (Baseline Climate Variables, the Core priority variables of the CMIP7 DR)')

    parser.add_argument('-r', '--retries', type=int, default=0,
                        help='number of times to retry publishing command if it fails (default: 0)')
    parser.add_argument('-s', '--start', type=int,
                        help='index to begin with in list of datasets (1 = first dataset)')
    parser.add_argument('-n', '--number', type=int,
                        help='number of datasets to use from list of datasets (default: all)')
    parser.add_argument('-id', '--dataset-ids', type=str,
                        help='dataset ids to use: comma-separated list, or file listing datasets')

    parser.add_argument('-c7', '--cmip7-dev', action='store_true', default=False,
                        help='TEMPORARY option for use with -d for CMIP7 ESGF-NG publishing')
    parser.add_argument('-api', '--api-method', type=int, default=3,
                        help='TEMPORARY specify how to use restful api to find out what datasets are already published')

    parser.add_argument('-ne', '--no-env', action='store_true', default=False,
                        help='disable environment check (user must sure correct env is activated)')

    parser.add_argument('-b', '--backup', action='store_true', default=False,
                            help='if inventory/datasets file already exists, make a backup of it before writing new one')

    parser.add_argument('-ecf', '--esgcet-config-file', type=str,
                        help='override default publisher config file for publishing (default is set in config-publisher.yaml)')
    

    args = parser.parse_args()

    if any([args.__dict__[action] for action in PUBLISHING_ACTIONS]):
        # Make list of the actions to be performed
        # actions = [d['short'] for action,d in PUBLISHING_ACTIONS.items() if args.__dict__[action]]
        actions = [action for action in PUBLISHING_ACTIONS if args.__dict__[action]]
    else:
        # User did not specify an action
        print('Specify at least one of these options (invoke with -h for more info): ')
        for action, d in PUBLISHING_ACTIONS.items():
            print(f'  {d["short"]}, --{action}')
        sys.exit()

    return args, actions


def main():
    args, actions = parse_args()

    # Get user-specific names for inventory or datasets json files, if passed
    if args.inventory_file:
        inventory_file = args.inventory_file
    if args.datasets_file:
        datasets_file = args.datasets_file

    if args.backup:
        # Rename previous files if they exist, to create a backup of the previous results
        # before they are overwritten by the new file.
        if args.inventory:
            backup_file(inventory_file)
        if args.datasets:
            backup_file(datasets_file)

    date_run = datetime.now(UTC)

    # Set up logging
    logger = logging.getLogger(__name__)
    date_run_str = date_run.strftime('%Y.%m.%d_%H.%M.%S_UTC')
    actions_str = '_'.join(actions)
    logfilename = Path(f'{actions_str}_{date_run_str}.log')
    logfile = init_logging(logger, logfilename)

    date_run_str = date_run.strftime(DATE_FORMAT)
    logger.info(f' Starting publish.py at {date_run_str}')
    time_taken = time.time()

    # Load dataset configuration settings from config file
    config_dat = load_config_file(args.config)
    project = config_dat['project']

    # Load publisher configuration settings from config file
    config_pub = load_config_file(CONFIG_FILES_DIR / 'config-publisher.yaml')
    dataset_template = config_pub['DRS'][project]['dataset']

    # Load optional experiments config file, if provided
    expts_config_file = Path('config-experiment.yaml')
    if expts_config_file.exists():
        config_expt = load_config_file(expts_config_file)
        print(f'Loaded experiment config file: {expts_config_file}')
    else:
        config_expt = {}

    # Decide if existing mapfiles can be overwritten
    if args.mapfile_clobber:
        mapfile_clobber = True
    else:
        mapfile_clobber = config_pub['mapfile']['clobber']

    if args.inventory:
        # Determine datasets to publish, write them to datasets_file
        logger.info(' * Doing inventory of datasets *')

        base_paths = config_dat['paths']  # top-level paths to search at
        dataset_paths = config_dat['inventory']  # datasets to search (dir path for some level in the DRS dir tree)

        path_template = config_pub['DRS'][project]['path']
        file_template = config_pub['DRS'][project]['file']  # not currently needed (but might be for some projects?)

        datasets = {}
        searched_base_paths = []
        inventory_time_taken = time.time()
        for base_path in base_paths:
            if os.path.exists(base_path):
                print('Searching base path: ' + base_path)
                searched_base_paths.append(base_path)
            else:
                print('Base path not found: ' + base_path)
            for dataset_path in dataset_paths:
                print('Searching path (relative to base path): ' + dataset_path)
                d = find_datasets(project,
                                  base_path, dataset_path,
                                  dataset_template, path_template, file_template,
                                  config_expt)
                datasets.update(d)
                del d

        datasets = OrderedDict({s : datasets[s] for s in sorted(datasets.keys(), key=str.lower)})

        dataset_sep = '.'
        dataset_parameters = [s.strip('{').strip('}') for s in dataset_template.split(dataset_sep)]
        param_unique_values = get_unique_param_values(datasets, dataset_parameters)
        if any([len(vals) > 0 for vals in param_unique_values.values()]):
            print('Unique parameter values:')
            for p in dataset_parameters:
                print(f'  {p} : ' + ', '.join(param_unique_values[p]))
        total_size = sum([info['size (bytes)'] for info in datasets.values()])
        total_size_str = file_size_str(total_size)
        inventory_time_taken = time.time() - inventory_time_taken
        out = OrderedDict({
            'Header' : {
                'date of inventory': datetime.now(UTC).strftime(DATE_FORMAT),
                'logfile': str(logfile),
                'time taken (s)': inventory_time_taken,
                'base paths searched': searched_base_paths,
                'dataset paths searched': dataset_paths,
                'no. of datasets found': len(datasets),
                'total size (bytes)': total_size,
                'total size (human readable)': total_size_str,
                'unique parameter values': param_unique_values,
        },
            'datasets' : datasets
        })
        print(f'Total size of datasets: {total_size} bytes, {total_size_str}')
        filepath = inventory_file
        with open(filepath, 'w') as f:
            json.dump(out, f, indent=4)
            print(f'Wrote {filepath} with {len(datasets)} datasets')
        logger.info(f' * Finished inventory *')


    ##############################################################################
    if args.datasets:
        # Using the inventory file as input, select datasets to be published
        logger.info(' * Determining publishable datasets *')

        # Load inventory
        filepath = inventory_file
        with open(filepath, 'r') as f:
            datasets = json.load(f)['datasets']
            print('Loaded ' + filepath)

        # Set flags that determine what gets done below
        search_esgf = not args.no_esgf_search
        check_data_request = not args.no_data_request
        do_validation = not args.no_validation
        search_esgf_ng = False
        if args.cmip7_dev:
            # TODO: revise all of this to make these choices less ad-hoc
            search_esgf = False
            check_data_request = False
            search_esgf_ng = True

        variables_file = args.variables
        if args.BCVs:
            # Shorthand for using the CMIP7 BCVs variables list in the config.
            # If user passed a filename via args.variables, this overrides it.
            variables_file = CONFIG_FILES_DIR / 'variables_info' / 'BCVs.json'
        if variables_file:
            with open(variables_file) as f:
                var_names = json.load(f)['Compound Name']
            # "realm" is not available from the inventory.
            # It's not required as part of the unique variable name in CMIP7, so prune it.
            var_names_no_realm = [s.partition('.')[-1] for s in var_names]
            # Confirm that this doesn't violate the uniqueness assumption
            assert len(set(var_names_no_realm)) == len(set(var_names))
            keep_var_names = var_names_no_realm
            keep_datasets = set()
            keep_variables = set()
            exclude_variables = set()
            for dataset_id, info in datasets.items():
                var_name = cmip7_compound_name_without_realm(info['params'])
                if var_name in keep_var_names:
                    keep_datasets.add(dataset_id)
                    keep_variables.add(var_name)
                else:
                    exclude_variables.add(var_name)
            n = len(datasets)
            datasets = {s: datasets[s] for s in keep_datasets}
            print(f'Retaining only variables listed in {variables_file}')
            print(f'  --> excluded {len(exclude_variables)} variable ({n-len(datasets)} datasets)')
            print(f'  --> kept {len(keep_variables)} variables ({len(datasets)} datasets)')

        # Apply filters from the config-datasets file
        config_dat = {'keep':{}, 'exclude':{}} | config_dat
        if config_dat['keep']:
            init_filter(config_dat['keep'])
            print('Keeping datasets with these parameter values:')
            show_params(config_dat['keep'], indent='  ')
            keep = set()
            for dataset_id, info in datasets.items():
                matches = match_params(info['params'], config_dat['keep'])
                if all(matches.values()):
                    keep.add(dataset_id)
            n = len(datasets)
            datasets = {s: datasets[s] for s in keep}
            print(f'  --> excluded {n-len(datasets)} datasets')
        if config_dat['exclude']:
            init_filter(config_dat['exclude'])
            print('Excluding datasets with these parameter values:')
            show_params(config_dat['exclude'], indent='  ')
            exclude = set()
            for dataset_id, info in datasets.items():
                matches = match_params(info['params'], config_dat['exclude'])
                if any(matches.values()):
                    exclude.add(dataset_id)
            n = len(datasets)
            datasets = {s: datasets[s] for s in datasets if s not in exclude}
            print(f'  --> excluded {n-len(datasets)} datasets')

        print(f'Retained {len(datasets)} datasets')

        # Filter based on dataset size
        if args.max_size:
            # Convert user's input string into a number in bytes
            max_size = parse_file_size_str(args.max_size)
            print(f'Keeping datasets with size up to {args.max_size} ({max_size} B, {file_size_str(max_size)})')
            # Prune datasets dict based on dataset size
            keep = set()
            for dataset_id, info in datasets.items():
                if info['size (bytes)'] <= max_size:
                    keep.add(dataset_id)
            n = len(datasets)
            datasets = {s: datasets[s] for s in keep}
            print(f'  --> excluded {n-len(datasets)} datasets')
        if args.min_size:
            # Convert user's input string into a number in bytes
            min_size = parse_file_size_str(args.min_size)
            print(f'Keeping datasets with size at least {args.min_size} ({min_size} B, {file_size_str(min_size)})')
            # Prune datasets dict based on dataset size
            keep = set()
            for dataset_id, info in datasets.items():
                if info['size (bytes)'] >= min_size:
                    keep.add(dataset_id)
            n = len(datasets)
            datasets = {s: datasets[s] for s in keep}
            print(f'  --> excluded {n-len(datasets)} datasets')

        # Ensure datasets with size zero and/or no files are discarded
        exclude = set()
        for dataset_id, info in datasets.items():
            if info['size (bytes)'] == 0 or info['no. of files'] == 0:
                exclude.add(dataset_id)
        if len(exclude) > 0:
            n = len(datasets)
            keep = [s for s in datasets if s not in exclude]
            datasets = {s: datasets[s] for s in keep}
            print(f'  --> excluded {n-len(datasets)} datasets that had zero size and/or no valid files')

        # Filter based on other criteria
        if do_validation:
            # Check stamp of approval and other validation criteria
            check_a4d_validation_status(datasets, VALIDATION_FILE)
        else:
            print('WARNING: validation filtering is off')
        if check_data_request:
            # Check which datasets are requested in the project's data request, exclude those that aren't
            dr_validation_file = get_dreq_validation_file(project, repo_path)
            datasets = data_request_checks(datasets, dr_validation_file)
        else:
            print('WARNING: data request filtering is off')

        dataset_sep = '.'
        dataset_parameters = [s.strip('{').strip('}') for s in dataset_template.split(dataset_sep)]
        param_unique_values = get_unique_param_values(datasets, dataset_parameters)

        if search_esgf:
            # Check which datasets are already published
            index_node = config_pub['search_esgf']['index_node']
            print(f'Checking for already published datasets by searching {index_node}')

            published_datasets = search(param_unique_values, dataset_parameters, project, index_node,
                                        verbose=config_pub['search_esgf']['verbose'],
                                        show_browser_url=config_pub['search_esgf']['show_browser_url'],
                                        keep_params=None,
                                        )

            keep = set(datasets.keys()).difference(set(published_datasets))
            n = len(datasets)
            datasets = {s: datasets[s] for s in keep}
            if len(datasets) == n:
                print('None of the datasets are already published')
            elif len(datasets) == 0:
                print('All of the datasets are already published')
            else:
                print(f'Removed {n-len(datasets)} already-published datasets from publishing list (keeping {len(datasets)})')

        if search_esgf_ng:
            # # Check which datasets are already published by searching ESGF-NG.
            # # TODO: figure out whether or not this should replace the above search_esgf call.

            # index_node = config_pub['search_esgf_ng']['index_node']
            # print(f'Checking for already published datasets by searching {index_node}')

            # published_datasets = search_ng(param_unique_values, dataset_parameters, project, index_node,
            #                             # verbose=config_pub['search_esgf']['verbose'],
            #                             # show_browser_url=config_pub['search_esgf']['show_browser_url'],
            #                             # keep_params=None,
            #                             )



            # Temporary option (Aug 2026) while figuring out best way to query ESGF-NG via api.
            #
            # The assumption here is that if a dataset is already published, a URL will exist of the form:
            #   https://discovery.{where}.esgf.io/collections/CMIP7/items/{dataset_id}
            # Example:
            #   https://discovery.east.esgf.io/collections/CMIP7/items/MIP-DRS7.CMIP7.CMIP.CCCma.CanESM5-1.piControl.r1i1p2f1.glb.mon.uas.tavg-h10m-hxy-u.g120.v20190429
            #
            # Use this to determine what's already published.
            if search_esgf:
                raise Exception('this is a stopgap for proper ESGF search')
            index_node = 'east'
            # index_node = 'west'

            keep = []
            n = len(datasets)

            if args.api_method == 1:
                for dataset_id in datasets:
                    url = f'https://discovery.{index_node}.esgf.io/collections/CMIP7/items/{dataset_id}'
                    response = requests.get(url).json()
                    # print(url)
                    if 'code' in response:
                        if response['code'] == "NotFoundError":
                            # Dataset was not found, therefore is not already published
                            keep.append(dataset_id)

                            # Example of returned json:
                            #{"code":"NotFoundError","description":"Item MIP-DRS7.CMIP7.CMIP.CCCma.CanESM5-1.piControl.r1i1p2f1.glb.mon.boovas.tavg-h10m-hxy-u.g120.v20190429 does not exist inside Collection CMIP7"}'

                datasets = {s: datasets[s] for s in keep}
                del keep

            elif args.api_method == 2:
                limit = 10000000000 # set large enough to get all datasets on ESGF

                limit = str(limit)
                url = f'https://discovery.east.esgf.io/collections/CMIP7/items?fields=id,properties.retracted&limit={limit}'
                print(f'Checking for already-published datasets by searching:\n  {url}')
                response = requests.get(url).json()

                outfile = 'published_datasets.json'
                with open(outfile, 'w') as f:
                    json.dump(response, f, indent=2)
                    print('Wrote ' + outfile)

                # Get list of published dataset id's
                exclude = []
                for d in response['features']:
                    dataset_id = d['id']
                    retracted = bool(d['properties']['retracted'])
                    if not retracted:
                        exclude.append(dataset_id)

                datasets = {s: datasets[s] for s in datasets if s not in exclude}
                del exclude

            elif args.api_method == 3:
                # Use STAC API
                url_endpoint = f"https://discovery.{index_node}.esgf.io"
                client = Client.open(url_endpoint)
                print(f'Searching ESGF-NG using STAC API for endpoint: {url_endpoint}')
                exclude = set()
                for source_id in param_unique_values['source_id']:
                    for experiment_id in param_unique_values['experiment_id']:
                        query = {
                            'collections': [STAC_COLLECTION[project]],
                            'query': {
                                f'{project}:source_id': {"eq": source_id},
                                f'{project}:experiment_id': {"eq": experiment_id},
                            }
                        }
                        search = client.search(**query)
                        items = search.item_collection()
                        dataset_ids = [item.id for item in items]
                        print(f'  Found {len(dataset_ids)} published datasets for source_id={source_id} and experiment_id={experiment_id}')
                        exclude.update(dataset_ids)
                        del dataset_ids
                print(f'  TOTAL no. of published datasets: {len(exclude)}')
                datasets = {s: datasets[s] for s in datasets if s not in exclude}

                exclude = sorted(exclude, key=str.lower)
                outfile = 'published_datasets.txt'
                w = '\n'.join(exclude) + '\n'
                with open(outfile, 'w') as f:
                    f.write(w)
                    print(f'Wrote {outfile} listing {len(exclude)} published datasets')
                del exclude

            else:
                raise ValueError(f'Which ad-hoc API method should be used?')


            if len(datasets) == n:
                print('None of the datasets are already published')
            elif len(datasets) == 0:
                print('All of the datasets are already published')
            else:
                print(f'Removed {n-len(datasets)} already-published datasets from publishing list (keeping {len(datasets)})')

        datasets = OrderedDict({s : datasets[s] for s in sorted(datasets.keys(), key=str.lower)})
        param_unique_values = get_unique_param_values(datasets, dataset_parameters)
        if any([len(vals) > 0 for vals in param_unique_values.values()]):
            print('Unique parameter values:')
            for p in dataset_parameters:
                print(f'  {p} : ' + ', '.join(param_unique_values[p]))
        out = OrderedDict({
            'Header' : {
                'date of search' : datetime.now(UTC).strftime(DATE_FORMAT),
                'logfile': str(logfile),
                'inventory file' : inventory_file,
                'no. of datasets retained' : len(datasets),
                'unique parameter values' : param_unique_values,
        },
            'datasets' : datasets
        })
        # Report total size of datasets
        size = 0
        for dataset_id, info in datasets.items():
            size += info['size (bytes)']
        total_size = file_size_str(size)
        out['Header'].update({
            'total size (all datasets)': total_size
        })
        msg = f'Total size of publishable datasets: {total_size}'
        if args.inventory:
            msg = f'Total size of inventoried datasets: {total_size}'
        print(msg)

        filepath = datasets_file
        with open(filepath, 'w') as f:
            json.dump(out, f, indent=4)
            print(f'Wrote {filepath} with {len(datasets)} datasets')
        logger.info(f' * Finished finding publishable datasets *')

    # config_dat is not used after this point since all info on datasets to be published
    # should be in the output json file datasets_file.
    del config_dat

    ##############################################################################
    if args.mapfile or args.publish:

        # Load info on datasets to publish
        filepath = datasets_file
        with open(filepath, 'r') as f:
            datasets = json.load(f)['datasets']
            print('Loaded ' + filepath)

        dataset_ids = sorted(datasets.keys(), key=str.lower)

        if args.dataset_ids:
            if os.path.exists(args.dataset_ids):
                with open(args.dataset_ids) as f:
                    dataset_ids = f.readlines()
            else:
                dataset_ids = args.dataset_ids.split(',')
            dataset_ids = [s.strip() for s in dataset_ids]

        if args.start is not None:
            assert args.start >= 1, f'Start number (-s) must be 1 or higher'
            dataset_index = args.start - 1
            dataset_ids = dataset_ids[dataset_index:]
        if args.number is not None:
            assert args.number >=1, f'Number of datasets (-n) must be 1 or higher'
            dataset_ids = dataset_ids[:args.number]

        datasets = OrderedDict({s : datasets[s] for s in dataset_ids})
        del dataset_ids

        do_cmds = not args.dry_run

    ##############################################################################
    if args.mapfile:
        # Generate mapfiles. These are small files containing info about each dataset,
        # including the checksums of its files.
        logger.info(' * Generating mapfiles *')

        if do_cmds and not args.no_env:
            # Check that correct env is activated
            check_env(config_pub['mapfile'])

        # Get info to construct mapfile paths
        mapfile_path_template = config_pub['mapfile']['mapfile_subdir'][project]
        mapfile_base_path = config_pub['mapfile']['mapfile_dir']
        if not os.path.exists(mapfile_base_path):
            os.makedirs(mapfile_base_path)

        # Get mapfile template, used to determine if a mapfile already exists
        dataset_template = config_pub['DRS'][project]['dataset']
        mapfile_template = dataset_template + os.path.extsep + 'map'
        # Example mapfile name for CMIP6:
        #   CMIP6.DCPP.CCCma.CanESM5.dcppB-forecast.s2022-r1i1p2f1.Amon.tas.gn.v20190429.map

        # Get command template(s)
        commands = config_pub['mapfile']['commands']

        # Loop over datasets to create a mapfile for each one
        n = len(datasets)
        k = 0
        for dataset_id, info in datasets.items():
            k += 1
            msg = f'Generating mapfile for dataset ({k} of {n}): {dataset_id} ({info["size (human readable)"]})'
            print(f'\n{msg}')
            logger.info(f' {msg}')
            cmd_args = {
                'mapfile_path': os.path.normpath(os.path.join(
                    mapfile_base_path, mapfile_path_template.format(**info['params'])
                    )),
                'dataset_path': info['path'],
                'project': project,
            }
            if not mapfile_clobber:
                filename = mapfile_template.format(**info['params'])
                filepath = os.path.join(cmd_args['mapfile_path'], filename)
                if os.path.exists(filepath):
                    print('Not overwriting existing mapfile: ' + filepath)
                    continue

            # Run commands to generate mapfile for this dataset
            cmd_results = exec_cmds(commands, cmd_args, do_cmds)

            if do_cmds:
                # Write logfile summarizing the results of commands
                for msg in log_cmds(dataset_id, cmd_results):
                    logger.info(msg)

    ##############################################################################
    if args.publish:
        # Publish to ESGF. This assumes that mapfiles have already been generated.
        logger.info(' * Publishing to ESGF *')

        if do_cmds and not args.no_env:
            # Check that correct env is activated
            check_env(config_pub['publish'])

        # Get info to construct mapfile paths
        mapfile_path_template = config_pub['mapfile']['mapfile_subdir'][project]
        mapfile_base_path = config_pub['mapfile']['mapfile_dir']

        # Get command template(s)
        commands = config_pub['publish']['commands']
        if args.no_xarray:
            # Convenience option to add --no-xarray argument to esgpublish command.
            # Intention of this wrapper is that publisher command(s) are set in config-publisher.yaml.
            # However we only need to use --no-xarray for large datasets, so it's useful
            # to be able to specify it as a command-line argument to publish.py instead
            # of modifying config-publisher.yaml often (error-prone) or having more than
            # one config-publisher.yaml (confusing). Can use in conjuntion with -min argument.
            for k,cmd in enumerate(commands):
                if cmd.startswith('esgpublish'):
                    commands[k] = cmd + ' --no-xarray'

        # Loop over datasets to publish each one
        n = len(datasets)
        k = 0
        failed_datasets = []
        succeeded_datasets = []
        for dataset_id, info in datasets.items():
            k += 1
            msg = f'Publishing dataset ({k} of {n}): {dataset_id} ({info["size (human readable)"]})'
            print(f'\n{msg}')
            logger.info(f' {msg}')

            # Find mapfile for this dataset
            mapfile_path = os.path.join(mapfile_base_path, mapfile_path_template.format(**info['params']))
            mapfile = dataset_id + os.path.extsep + 'map'
            cmd_args = {
                'mapfile': os.path.normpath(os.path.join(mapfile_path, mapfile)),
                'esgcet_config_file': config_pub['publish']['esgcet_config_file']
            }
            if args.esgcet_config_file:
                cmd_args['esgcet_config_file'] = args.esgcet_config_file
            if not os.path.exists(cmd_args['mapfile']):
                print('Mapfile not found: ' + cmd_args['mapfile'])
                continue
            # Check that mapfile is up to date
            if not check_mapfile(cmd_args['mapfile'], info):
                print('Mapfile validation failed: ' + cmd_args['mapfile'])
                continue

            # Run commands to publish this dataset
            cmd_results = exec_cmds(commands, cmd_args, do_cmds, retries=args.retries)

            if do_cmds:
                # Write logfile summarizing the results of commands
                for msg in log_cmds(dataset_id, cmd_results):
                    logger.info(msg)
                # If publishing failed, add dataset to list of failed datasets
                if cmd_results[-1]['exit_status'] == 0:
                    succeeded_datasets.append(dataset_id)
                else:
                    failed_datasets.append(dataset_id)

            # If QC report output file was created, move it to a subdir to avoid cluttering up the work dir
            qc_report_file = f'{dataset_id}.ccreport'
            if os.path.exists(qc_report_file):
                if not os.path.exists(QC_REPORTS_DIR):
                    os.makedirs(QC_REPORTS_DIR)
                shutil.move(qc_report_file, os.path.join(QC_REPORTS_DIR, qc_report_file))

        print(f'\nPublishing succeeded for {len(succeeded_datasets)} datasets')

        if do_cmds and len(failed_datasets) > 0:
            print(f'WARNING: {len(failed_datasets)} datasets failed to publish')
            # Determine which variables failed, since problems are usually variable-specific
            failed_variables = set()
            for dataset_id in failed_datasets:
                info = datasets[dataset_id]
                params = info['params']
                if project == 'cmip7':
                    var_name = cmip7_compound_name_without_realm(params)
                elif project == 'cmip6plus':
                    var_name = cmip6_compound_name(params)
                else:
                    print(f'Skipping variable name determination for project {project}')
                    break
                failed_variables.add(var_name)
            failed_variables = sorted(failed_variables, key=str.lower)
            print(f'These contained {len(failed_variables)} failed variables:')
            for var_name in failed_variables:
                print(f'  {var_name}')
            # Write json file listing failed datasets and variables
            out = OrderedDict({
                'Header' : {
                    'date of run': datetime.now(UTC).strftime(DATE_FORMAT),
                    'logfile': str(logfile),
                    'time taken (s)': time_taken,
                    'no. of datasets failed to publish': len(failed_datasets),
                    'no. of failed variables': len(failed_variables),
                },
                'failed variables': failed_variables,
                'failed datasets': failed_datasets
            })
            outfile = 'failed_datasets.json'
            with open(outfile, 'w') as f:
                json.dump(out, f, indent=4)
                print(f'Wrote {outfile} listing {len(failed_datasets)} failed datasets and {len(failed_variables)} failed variables')
            # Write txt file listing the dataset id's of failed datasets
            # (this makes it easy to retry them by rerunning with the -id option)
            outfile = 'failed_datasets.txt'
            with open(outfile, 'w') as f:
                f.write('\n'.join(failed_datasets))
                print(f'Wrote {outfile}')

    ##############################################################################

    time_taken = time.time() - time_taken
    fmt = '%.2f'
    time_msg = f'Total time taken: {fmt % time_taken} s ({fmt % (time_taken/60)} min, {fmt % (time_taken/3600)} hr)'
    # logger.info(time_msg)
    print(time_msg)
    print(f'Wrote logfile: {logfile}')
    print(dedent(f'''
        {time_msg.strip()}
        Wrote logfile: {logfile}
        '''))


if __name__ == '__main__':
    main()

