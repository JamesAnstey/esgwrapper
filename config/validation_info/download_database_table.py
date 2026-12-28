'''
Query A4D validation database to get validation status of variables.
Author: Kristi Webb

The following package is required in the env:
    pip install psycopg2-binary

Steps to run it (the activated env must include psycopg2):
    ssh hpcr7-vis1
    source your_env/bin/activate
    python download_database_table.py --database_name CMIP7_CanESM5.1

get_validation_statuses.py calls this script to query the database for csv_version = 3.
'''

import argparse
import os

from sqlalchemy import (
    create_engine, 
    text,
    bindparam,
)
import pandas as pd


VALIDATAION_DB_URI_BASE = 'postgresql://scrd115@localhost:44051/'

VALIDATION_RUNS = {"CMIP7_CanESM6.0": ['v6-hst-diag-o19', 'v6-c7-s11-hist-p', 'v6-c7-s02-hist-p', 'v6-c7-jl31-hist-p', 'v6-c7-j12-hist_v3', 'v6-c7-j12-hist_v2', 'v6-c7-j12-hist', 'c7-v60-may8-ref', 'c7-v60-t-rnafix-1_v2', 'c7-v60-t-rnafix-1'], 
                   "CMIP7_CanESM5.1": ['v51-c7-jl31-hist-p', 'v51-c7-j12-hist_v3', 'v51-c7-j12-hist_v2', 'v51-c7-j12-hist', 'v51-c7-may19-pic', 'c7-v51-t-rnafix-1 v2', 'c7-v51-t-rnafix-1'], 
                   }

def get_validation_db_engine( val_database_name ):

    val_db_engine = create_engine( VALIDATAION_DB_URI_BASE + val_database_name )
    # test connection
    with val_db_engine.connect():
        pass
        
    return val_db_engine

def query_db(engine=None, query='', params=None, one=False, conn=None):
    def _query_db(conn, params):
        """
        Execute a SQL query safely, expanding list parameters for IN clauses.

        Args:
            conn: SQLAlchemy connection object.
            query: SQL query string, with named parameters like :param_name
            params: dictionary of parameters

        Returns:
            List of dictionaries (rows)
        """
        params = params or {}

        # Detect list parameters and bind them with expanding=True
        bind_params = []
        for key, value in params.items():
            if isinstance(value, (list, tuple)):
                bind_params.append(bindparam(key, expanding=True))

        stmt = text(query)
        if bind_params:
            stmt = stmt.bindparams(*bind_params)
                
        try:
            result = conn.execute(stmt, params)
        except Exception as e:
            query_ = query.replace('\n','')
            raise Exception(f"Failed to _query_db for input query={query_},  params={params}: {e}")
        
        if result.returns_rows:
            rows = result.mappings().all()
            rows = [dict(row) for row in rows]  # Convert RowMapping to dict
            column_keys = list(result.keys())
            if len(column_keys) == 1:
                return [row[column_keys[0]] for row in rows if [column_keys[0]]]
            return rows if not one else rows[0] if rows else None

        return None

    if conn:
        return  _query_db(conn, params)
        
    with engine.connect() as conn_:
        return  _query_db(conn_, params)


def check_tables( engine, tables):
    import warnings
    
    # Get existing tables in the database
    
    query = """
        SELECT
            table_name,
            column_name
        FROM information_schema.columns
        WHERE table_schema = 'public'
    """

    columns = pd.DataFrame(query_db(engine, query))

    # Map table names to their available columns
    table_columns = (
        columns.groupby('table_name')['column_name']
        .apply(set)
        .to_dict()
    )

    valid_tables = []

    for table in tables:

        if table not in table_columns:
            warnings.warn(f"Validation table '{table}' does not exist. Skipping.")
            continue

        required_columns = {
            'uid',
            'diagnostic_config_hash',
            'status',
            'source_filepath'
        }

        missing_columns = required_columns - table_columns[table]

        if missing_columns:
            warnings.warn(
                f"Validation table '{table}' is missing columns "
                f"{sorted(missing_columns)}."
            )
            # continue

        valid_tables.append(table)

    return valid_tables, table_columns


def find_missing_sources(df, engine, tables):

    tables, table_columns = check_tables( engine, tables )

    # Build a union of candidate source files
    lookup_queries = []
    for priority, table in enumerate(tables):

        has_source_filepath = (
            'source_filepath' in table_columns[table]
        )

        source_filepath_col = (
            f'r{priority}.source_filepath'
            if has_source_filepath
            else 'NULL'
        )
    
        lookup_queries.append(f"""
            SELECT
                r{priority}.uid,
                r{priority}.diagnostic_config_hash,
                {source_filepath_col} AS source_filepath,
                '{table}' AS source_run,
                {priority} AS priority
            FROM "{table}" AS r{priority}
            WHERE r{priority}.status <> 'unexamined'
        """)

    lookup_query = "\nUNION ALL\n".join(lookup_queries)
    query = f"""
        WITH candidate_sources AS (
            {lookup_query}
        ),
        ranked_sources AS (
            SELECT
                uid,
                diagnostic_config_hash,
                source_filepath,
                source_run,
                ROW_NUMBER() OVER (
                    PARTITION BY uid, diagnostic_config_hash
                    ORDER BY priority
                ) AS rn
            FROM candidate_sources
        )
        SELECT
            uid,
            diagnostic_config_hash,
            source_filepath,
            source_run
        FROM ranked_sources
        WHERE rn = 1;
    """

    source_files = pd.DataFrame(query_db(engine, query))

    # Only update rows with missing source_filepath
    missing = df['source_filepath'].isna()

    df = df.merge(
        source_files,
        on=['uid', 'diagnostic_config_hash'],
        how='left',
        suffixes=('', '_resolved')
    )

    mask = df['source_filepath'].isna() & df['source_filepath_resolved'].notna()

    df.loc[mask, 'source_filepath'] = df.loc[mask, 'source_filepath_resolved']
    df.loc[mask, 'source_run'] = df.loc[mask, 'source_run_resolved']

    df.drop(
        columns=['source_filepath_resolved', 'source_run_resolved'],
        inplace=True
    )
    return df

def main( database_name, **extras ):

    engine = get_validation_db_engine( database_name )

    # get a list of all model runs used to aggregate variable statuses
    query = "SELECT DISTINCT source_run FROM relation_variable_diagnostics;"
    source_runs = query_db( engine, query )

    # if len( source_runs )==1:
    #     source_run = source_runs[0]

    #     query = f"""
    #         SELECT v.uid, v.aggregate_status, dr.cmip7_compound_name, r.source_run, r.diagnostic_config_hash, s.source_filepath 
    #         FROM relation_variable_diagnostics r
    #         JOIN latest_data_request dr
    #             ON r.uid = dr.uid
    #         LEFT JOIN variable_status v
    #             ON r.uid = v.uid 
    #         LEFT JOIN "{source_run}" s
    #             ON r.uid = s.uid 
    #             AND r.diagnostic_config_hash = s.diagnostic_config_hash
    #             AND r.source_run = '{source_run}'
    #         ;
    #     """
    #     results = query_db( engine, query )
    # else:
    #     raise Exception("Resolving SQL query from multiple source paths not yet configured")


    # build a UNION ALL of all source tables
    source_union = "\nUNION ALL\n".join(
        f"""
        SELECT
            '{source_run}' AS source_run,
            uid,
            diagnostic_config_hash,
            source_filepath
        FROM "{source_run}"
        """
        for source_run in source_runs
    )

    query = f"""
        WITH sources AS (
        {source_union}
        )
        SELECT
            v.uid,
            v.aggregate_status,
            dr.cmip7_compound_name,
            r.source_run,
            r.diagnostic_config_hash,
            s.source_filepath
        FROM relation_variable_diagnostics r
        JOIN latest_data_request dr
            ON r.uid = dr.uid
        LEFT JOIN variable_status v
            ON r.uid = v.uid
        LEFT JOIN sources s
            ON r.uid = s.uid
            AND r.diagnostic_config_hash = s.diagnostic_config_hash
            AND r.source_run = s.source_run
        ;
        """
    results = query_db( engine, query )

    df = pd.DataFrame(results)

    # fill in missing source files
    missing_source_filepaths = df.query("source_filepath.isnull()")
    if missing_source_filepaths.size > 0 and database_name in VALIDATION_RUNS:
        df = find_missing_sources(df, engine, VALIDATION_RUNS[database_name])
    

    def parse_value( s ):
        if isinstance(s,str):
            return os.path.basename(os.path.dirname(s)) 
        return s

    df['CMOR_output_version'] = [ parse_value(source_filepath)
                                    for source_filepath in df.source_filepath.values ]

    outfile = f"variable_status_{database_name}_v3.csv"
    df.to_csv( outfile, index=False )
    print(f'Saved to: {outfile}')


    

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=""
    )
    parser.add_argument(
        "--database_name",
        type=str,
        required=True,
        help="Name of validation database",
    )
    args = parser.parse_args()
    main(**vars(args))
