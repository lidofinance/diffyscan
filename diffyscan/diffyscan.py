import argparse
import difflib
import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from . import __version__
from .utils.allowed_diffs import (
    build_bytecode_suggestion_entry,
    build_effective_allowed_diffs,
    build_source_suggestion_entry,
    evaluate_bytecode_rules,
    evaluate_source_rules,
    normalize_source_hunks,
    render_suggestion_snippet,
    summarize_bytecode_uncovered,
    summarize_source_uncovered_hunks,
)
from .utils.binary_verifier import analyze_bytecode_diff, log_bytecode_diff_analysis
from .utils.calldata import get_calldata
from .utils.common import load_config, load_env
from .utils.constants import DIFFS_DIR, LOGS_PATH, START_TIME
from .utils.custom_exceptions import (
    BaseCustomException,
    CalldataError,
    CompileError,
    DeploymentSimulationError,
)
from .utils.explorer import (
    compile_contract_from_explorer,
    get_contract_from_explorer,
    get_explorer_chain_id,
    get_solc_sources,
    merge_libraries,
    parse_compiled_contract,
)
from .utils.github import (
    get_file_from_github,
    get_file_from_github_recursive,
    resolve_dep,
)
from .utils.logger import logger
from .utils.node_handler import (
    get_bytecode_from_node,
    get_chain_id,
    get_constructor_arguments_from_creation,
    simulate_deployment,
)


def _fetch_github_source(
    path_to_file: str,
    config: dict,
    github_api_token: str,
    recursive_parsing: bool,
    cache_github: bool,
) -> str | None:
    repo, dep_name = resolve_dep(path_to_file, config)
    if not dep_name:
        repo = config["github_repo"]

    assert repo is not None
    fetcher = (
        get_file_from_github_recursive if recursive_parsing else get_file_from_github
    )
    return fetcher(github_api_token, repo, path_to_file, dep_name, cache_github)


def _build_github_solc_input(
    contract_source_code,
    config,
    github_api_token,
    recursive_parsing,
    cache_github,
    extra_source_paths=None,
):
    solc_input = contract_source_code["solcInput"]
    sources = get_solc_sources(solc_input)
    updated_sources = {}
    missing = []

    # Append extra sources after the explorer set, skipping paths already
    # present so the same file isn't fetched twice.
    paths = list(sources) + [
        path for path in (extra_source_paths or []) if path not in sources
    ]

    for path_to_file in paths:
        if path_to_file in updated_sources:
            continue
        # A flat explorer source is keyed by the contract name alone; the
        # source diff looks it up as <name>.sol, so do the same here.
        github_path = (
            f"{path_to_file}.sol"
            if "/" not in path_to_file and "." not in path_to_file
            else path_to_file
        )
        github_file = _fetch_github_source(
            github_path,
            config,
            github_api_token,
            recursive_parsing,
            cache_github,
        )

        if not github_file:
            missing.append(path_to_file)
            continue

        updated_sources[path_to_file] = {"content": github_file}

    if "sources" in solc_input:
        github_solc_input = dict(solc_input)
        github_solc_input["sources"] = updated_sources
    else:
        github_solc_input = {"sources": updated_sources}

    return github_solc_input, missing


def _bytecode_result(
    contract_address: str,
    contract_name: str,
    *,
    status: str,
    match: bool,
    has_diff: bool = True,
    matched_rule: dict | None = None,
    matched_facets: list | None = None,
    suggestion_entry: dict | None = None,
    uncovered: list[str] | None = None,
    error: str | None = None,
) -> dict:
    return {
        "contract_address": contract_address,
        "contract_name": contract_name,
        "status": status,
        "match": match,
        "has_diff": has_diff,
        "matched_rule": matched_rule,
        "matched_facets": matched_facets or [],
        "suggestion_entry": suggestion_entry,
        "uncovered": uncovered or [],
        "error": error,
    }


def run_bytecode_diff(
    contract_address_from_config,
    contract_name_from_config,
    contract_source_code,
    config,
    github_api_token,
    recursive_parsing,
    cache_github,
    remote_rpc_url,
    allowed_rules,
):
    address_name = f"{contract_address_from_config} : {contract_name_from_config}"
    logger.divider()
    logger.info(f"Binary bytecode comparison started for {address_name}")

    explorer_libraries = contract_source_code.get("libraries")
    manual_libraries = config.get("bytecode_comparison", {}).get("libraries")
    libraries = merge_libraries(explorer_libraries, manual_libraries)
    evm_version = contract_source_code.get("evm_version")
    explorer_constructor_arguments = contract_source_code.get("constructor_arguments")

    _log_explorer_bytecode_metadata(
        explorer_constructor_arguments,
        evm_version,
        explorer_libraries,
        manual_libraries,
    )

    extra_sources_cfg = (config.get("bytecode_comparison") or {}).get(
        "extra_sources"
    ) or {}
    extra_source_paths: list[str] = next(
        (
            paths
            for addr, paths in extra_sources_cfg.items()
            if addr.lower() == contract_address_from_config.lower()
        ),
        [],
    )

    github_solc_input, missing_sources = _build_github_solc_input(
        contract_source_code,
        config,
        github_api_token,
        recursive_parsing,
        cache_github,
        extra_source_paths,
    )
    if missing_sources:
        missing_preview = ", ".join(missing_sources[:5])
        more = ""
        if len(missing_sources) > 5:
            more = f" (and {len(missing_sources) - 5} more)"
        raise CompileError(
            "missing GitHub sources for bytecode compilation; "
            f"count={len(missing_sources)}; first={missing_preview}{more}"
        )

    github_contract_source = dict(contract_source_code)
    github_contract_source["solcInput"] = github_solc_input
    target_compiled_contract = compile_contract_from_explorer(
        github_contract_source, libraries, evm_version
    )
    logger.okay("Compiled contract for bytecode comparison using GitHub sources")

    contract_creation_code, local_compiled_bytecode, immutables = (
        parse_compiled_contract(target_compiled_contract)
    )

    remote_deployed_bytecode = get_bytecode_from_node(
        contract_address_from_config, remote_rpc_url
    )

    def exact_match() -> dict:
        logger.okay("Bytecodes fully match")
        return _bytecode_result(
            contract_address_from_config,
            contract_name_from_config,
            status="exact",
            match=True,
            has_diff=False,
        )

    if local_compiled_bytecode == remote_deployed_bytecode:
        return exact_match()

    logger.info("Static bytecodes do not match, simulating constructor via eth_call")

    calldata = get_calldata(
        contract_address_from_config,
        target_compiled_contract,
        config.get("bytecode_comparison"),
        explorer_constructor_arguments,
        lambda: get_constructor_arguments_from_creation(
            contract_address_from_config, contract_creation_code, remote_rpc_url
        ),
    )
    deployment_call_data = _append_calldata(contract_creation_code, calldata)
    deployment_from = _get_deployment_from(
        config.get("bytecode_comparison"), contract_address_from_config
    )
    gas_limit = config.get("deployment_gas_limit")
    extra: dict[str, Any] = {}
    if deployment_from:
        logger.info("Using deployment simulation from config", deployment_from)
        extra["caller"] = deployment_from
    if gas_limit:
        extra["gas_limit"] = gas_limit
    local_deployed_bytecode = simulate_deployment(
        deployment_call_data, remote_rpc_url, **extra
    )

    if local_deployed_bytecode == remote_deployed_bytecode:
        return exact_match()

    base_analysis = analyze_bytecode_diff(
        local_deployed_bytecode,
        remote_deployed_bytecode,
        immutables,
    )
    analysis_cache: dict[str, dict] = {}

    def analysis_provider(rule: dict) -> dict:
        if "constructor_args" not in rule and "constructor_calldata" not in rule:
            return base_analysis

        cache_key = _constructor_rule_cache_key(rule)
        if cache_key in analysis_cache:
            return analysis_cache[cache_key]

        override_binary_config = _build_constructor_override_binary_config(
            contract_address_from_config,
            rule,
        )
        override_calldata = get_calldata(
            contract_address_from_config,
            target_compiled_contract,
            override_binary_config,
            None,
        )
        override_call_data = _append_calldata(
            contract_creation_code,
            override_calldata,
        )
        override_deployed_bytecode = simulate_deployment(
            override_call_data,
            remote_rpc_url,
            **extra,
        )
        analysis_cache[cache_key] = analyze_bytecode_diff(
            override_deployed_bytecode,
            remote_deployed_bytecode,
            immutables,
        )
        return analysis_cache[cache_key]

    evaluation = evaluate_bytecode_rules(
        base_analysis, allowed_rules, analysis_provider
    )

    suggestion_entry = None
    uncovered: list[str] = []
    if evaluation["status"] == "allowed":
        _log_allowed_diff("bytecode", address_name, evaluation)
    else:
        best_analysis = evaluation["best_analysis"]
        log_bytecode_diff_analysis(best_analysis)
        _log_uncovered_bytecode_diff(best_analysis)
        suggestion_entry = build_bytecode_suggestion_entry(best_analysis)
        uncovered = summarize_bytecode_uncovered(best_analysis)

    return _bytecode_result(
        contract_address_from_config,
        contract_name_from_config,
        status=evaluation["status"],
        match=evaluation["status"] == "exact",
        matched_rule=evaluation["matched_rule"],
        matched_facets=evaluation["matched_facets"],
        suggestion_entry=suggestion_entry,
        uncovered=uncovered,
    )


def run_source_diff(
    contract_address_from_config,
    contract_code,
    config,
    github_api_token,
    allowed_rules,
    recursive_parsing=False,
    cache_github=False,
    skip_user_input=False,
):
    source_files = get_solc_sources(contract_code["solcInput"])
    standard_json_format = is_standard_json_contract(source_files)

    explorer_hostname = config.get("explorer_hostname")
    explorer_chain_id = get_explorer_chain_id(config)
    logger.divider()
    logger.okay("Contract", contract_address_from_config)
    logger.okay("Blockchain explorer Hostname", explorer_hostname)
    if explorer_chain_id is not None:
        logger.okay("Blockchain explorer Chain ID", explorer_chain_id)
    else:
        logger.warn("Blockchain explorer Chain ID isn't set")
    logger.okay("Repo", config["github_repo"]["url"])
    logger.okay("Repo commit", config["github_repo"]["commit"])
    logger.okay("Repo relative root", config["github_repo"]["relative_root"])

    logger.divider()
    logger.info(
        f"Fetching source code from blockchain explorer {explorer_hostname} ..."
    )

    files_count = len(source_files)
    logger.okay("Contract", contract_code["name"])
    logger.okay("Files", files_count)

    if not skip_user_input:
        if sys.stdin.isatty():
            input("Press Enter to proceed...")
        else:
            logger.info("Skipping prompt (non-interactive stdin).")
        logger.divider()

    logger.info("Diffing...")

    file_results = []
    report_table = []

    for file_number, (path_to_file, source_code) in enumerate(
        source_files.items(), start=1
    ):
        source_path = path_to_file if standard_json_format else f"{path_to_file}.sol"
        filename = source_path.split("/")[-1]
        origin = source_path.split("/")[0]

        logger.update_info(f"File {file_number} / {files_count}", filename)

        github_file = _fetch_github_source(
            source_path,
            config,
            github_api_token,
            recursive_parsing,
            cache_github,
        )

        file_found = bool(github_file)
        github_content = github_file or ""
        explorer_content = source_code["content"]

        github_lines = github_content.splitlines()
        explorer_lines = explorer_content.splitlines()
        diff_report_filename = (
            f"{DIFFS_DIR}/{contract_address_from_config}/{filename}.html"
        )
        diff_html = difflib.HtmlDiff().make_file(github_lines, explorer_lines)
        Path(diff_report_filename).parent.mkdir(parents=True, exist_ok=True)
        with open(diff_report_filename, "w", encoding="utf-8") as report_file:
            report_file.write(diff_html)

        diff_lines = list(difflib.unified_diff(github_lines, explorer_lines))
        hunks = normalize_source_hunks(github_lines, explorer_lines)

        file_result = {
            "path": source_path,
            "filename": filename,
            "origin": origin,
            "file_found": file_found,
            "diff_report_filename": diff_report_filename,
            "diffs_count": len(diff_lines),
            "hunks": hunks,
            "github_line_count": len(github_lines),
            "explorer_line_count": len(explorer_lines),
        }
        file_results.append(file_result)
        report_table.append(
            [
                file_number,
                filename,
                file_found,
                len(diff_lines),
                origin,
                diff_report_filename,
            ]
        )

    logger.divider()

    files_found = sum(bool(file_result["file_found"]) for file_result in file_results)
    logger.info(f"Files found: {files_found} / {files_count}")

    identical_files = sum(
        bool(file_result["file_found"] and not file_result["hunks"])
        for file_result in file_results
    )
    logger.info(f"Identical files: {identical_files} / {files_found}")

    files_with_diffs = sum(bool(file_result["hunks"]) for file_result in file_results)
    logger.report_table(report_table)

    source_result = {
        "files_count": files_count,
        "files_found": files_found,
        "identical_files": identical_files,
        "files_with_diffs": files_with_diffs,
        "contract_address": contract_address_from_config,
        "contract_name": contract_code["name"],
        "files": file_results,
        "has_diff": files_with_diffs > 0,
    }

    evaluation = evaluate_source_rules(source_result, allowed_rules)
    suggestion_entry = None

    if evaluation["status"] == "allowed":
        _log_allowed_diff("source", contract_address_from_config, evaluation)
    elif evaluation["status"] == "failed":
        _log_uncovered_source_diff(source_result)
        suggestion_entry = build_source_suggestion_entry(source_result)

    source_result.update(
        {
            "status": evaluation["status"],
            "matched_rule": evaluation["matched_rule"],
            "matched_facets": evaluation["matched_facets"],
            "suggestion_entry": suggestion_entry,
        }
    )
    return source_result


def _load_canonical_etherscan_token() -> str | None:
    return load_env("ETHERSCAN_EXPLORER_TOKEN", masked=True, required=False)


def _load_explorer_token(config: dict) -> str:
    """Load explorer token from config env var name with legacy Etherscan fallback."""
    env_var = config.get("explorer_token_env_var")
    if not env_var and config.get("explorer_hostname") == "api.blockscout.com":
        # The PRO API puts the key in the URL; do not send the Etherscan key there.
        error_msg = (
            'Config with explorer_hostname "api.blockscout.com" needs '
            '"explorer_token_env_var" with a Blockscout PRO API key.'
        )
        logger.error(error_msg)
        raise ValueError(error_msg)
    if not env_var:
        logger.warn(
            'Config missing "explorer_token_env_var"; falling back to ETHERSCAN_EXPLORER_TOKEN'
        )
        token = _load_canonical_etherscan_token()
        if token:
            return token

        error_msg = (
            'Explorer token not found. Add "explorer_token_env_var" to the config '
            "or export ETHERSCAN_EXPLORER_TOKEN."
        )
        logger.error(error_msg)
        raise ValueError(error_msg)

    token = load_env(env_var, masked=True, required=False)
    if token:
        return token

    if env_var == "ETHERSCAN_TOKEN":
        token = _load_canonical_etherscan_token()
        if token:
            return token

        error_msg = (
            "Explorer token not found. Set ETHERSCAN_EXPLORER_TOKEN or restore the "
            "legacy ETHERSCAN_TOKEN env var."
        )
        logger.error(error_msg)
        raise ValueError(error_msg)

    error_msg = f'Explorer token not found in env ("{env_var}")'
    logger.error(error_msg)
    raise ValueError(error_msg)


def _setup_binary_comparison(config: dict) -> str:
    """Load RPC URL for bytecode comparison."""
    rpc_env_var = config.get("rpc_url_env_var", "REMOTE_RPC_URL")
    remote_rpc_url = load_env(rpc_env_var, masked=True, required=True)
    assert remote_rpc_url is not None  # guaranteed by required=True
    return remote_rpc_url


def _append_calldata(creation_code: str, calldata: str | None) -> str:
    if not calldata:
        return creation_code
    return creation_code + calldata


def _validate_config_address(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise CalldataError(f"{field_name} must be a hex string address")

    address = value.strip()
    if not address.startswith("0x") or len(address) != 42:
        raise CalldataError(f"{field_name} must be a 20-byte hex address")

    try:
        int(address[2:], 16)
    except ValueError as exc:
        raise CalldataError(f"{field_name} is not valid hex") from exc

    return address


def _get_deployment_from(
    binary_config: dict | None, contract_address: str
) -> str | None:
    if not isinstance(binary_config, dict):
        return None

    deployment_from = binary_config.get("deployment_from")
    if deployment_from is None:
        return None
    if not isinstance(deployment_from, dict):
        raise CalldataError(
            'Config key "bytecode_comparison.deployment_from" must be an object'
        )

    for addr, caller in deployment_from.items():
        if addr.lower() == contract_address.lower():
            return _validate_config_address(
                caller,
                f"bytecode_comparison.deployment_from.{addr}",
            )

    return None


def _log_explorer_bytecode_metadata(
    constructor_arguments: str | None,
    evm_version: str | None,
    explorer_libraries: dict | None,
    manual_libraries: dict | None,
) -> None:
    constructor_length = (
        "missing"
        if constructor_arguments is None
        else f"{len(constructor_arguments) // 2} bytes"
    )
    logger.okay("Explorer constructor calldata", constructor_length)
    logger.okay("Explorer EVM version", evm_version or "default")
    logger.okay(
        "Explorer library count",
        sum(len(libraries) for libraries in (explorer_libraries or {}).values()),
    )
    if manual_libraries:
        logger.warn(
            "Manual libraries override explorer metadata",
            sum(len(libraries) for libraries in manual_libraries.values()),
        )


def process_config(
    path: str,
    recursive_parsing: bool,
    enable_binary_comparison: bool,
    cache_explorer: bool,
    cache_github: bool,
    skip_user_input: bool = False,
    contract_filter: list[str] | None = None,
):
    logger.info(f"Loading config {path}...")
    config: dict = load_config(path)  # type: ignore[assignment]
    fail_on_contract_errors = not enable_binary_comparison or config.get(
        "fail_on_bytecode_comparison_error", True
    )

    source_stats = []
    bytecode_stats = []
    contract_errors = []
    matched_count = 0
    interrupted = False
    error: Exception | None = None
    remote_chain_id: int | None = None
    explorer_chain_id: int | None = None

    try:
        # Keep the configured chain even when credentials or RPC setup fail.
        explorer_chain_id = get_explorer_chain_id(config)
        effective_allowed_diffs = build_effective_allowed_diffs(config)

        enable_source_comparison = config.get("source_comparison", True)
        if not enable_source_comparison and not enable_binary_comparison:
            raise ValueError(
                f"Both source and bytecode comparisons are disabled in {path}. "
                "Enable source_comparison or remove --skip-binary-comparison."
            )

        explorer_token = _load_explorer_token(config)
        github_api_token = load_env("GITHUB_API_TOKEN", masked=True, required=True)

        remote_rpc_url = None
        if enable_binary_comparison:
            remote_rpc_url = _setup_binary_comparison(config)

        if not enable_source_comparison:
            logger.warn(
                f'Source code comparison is disabled in {path}. To enable, set "source_comparison": true in the config'
            )

        if enable_binary_comparison:
            assert remote_rpc_url is not None
            logger.info("Getting remote chain ID...")
            remote_chain_id = get_chain_id(remote_rpc_url)
            logger.okay("Remote chain ID", remote_chain_id)

        explorer_hostname = config.get("explorer_hostname")
        if explorer_hostname is None:
            explorer_hostname_env_var = config.get("explorer_hostname_env_var")
            if explorer_hostname_env_var is not None:
                explorer_hostname = load_env(explorer_hostname_env_var, required=True)
                config["explorer_hostname"] = explorer_hostname
        if explorer_hostname is None:
            logger.warn('Failed to find "explorer_hostname" in the config')
        assert explorer_hostname is not None, "explorer_hostname is required"

        # Apply contract filter if specified
        filter_set = (
            set(addr.lower() for addr in contract_filter) if contract_filter else None
        )

        for contract_address, contract_name in config["contracts"].items():
            if filter_set and contract_address.lower() not in filter_set:
                continue
            matched_count += 1
            try:
                contract_code = get_contract_from_explorer(
                    explorer_token,
                    explorer_hostname,
                    contract_address,
                    contract_name,
                    explorer_chain_id,
                    cache_explorer,
                )

                address_key = contract_address.lower()
                source_rules = effective_allowed_diffs["source"].get(address_key, [])
                bytecode_rules = effective_allowed_diffs["bytecode"].get(
                    address_key, []
                )

                if enable_source_comparison:
                    source_result = run_source_diff(
                        contract_address,
                        contract_code,
                        config,
                        github_api_token,
                        source_rules,
                        recursive_parsing,
                        cache_github,
                        skip_user_input,
                    )
                    source_stats.append(source_result)

                if enable_binary_comparison:
                    try:
                        bytecode_result = run_bytecode_diff(
                            contract_address,
                            contract_name,
                            contract_code,
                            config,
                            github_api_token,
                            recursive_parsing,
                            cache_github,
                            remote_rpc_url,
                            bytecode_rules,
                        )
                        bytecode_stats.append(bytecode_result)
                    except BaseCustomException as exc:
                        any_rule = _find_any_rule(bytecode_rules)
                        if (
                            isinstance(exc, DeploymentSimulationError)
                            and any_rule is not None
                        ):
                            logger.warn(
                                f"Bytecode comparison error suppressed by "
                                f'"any" rule: {exc}'
                            )
                            logger.warn(
                                "Matched allowlist rule",
                                any_rule.get("reason"),
                            )
                            bytecode_stats.append(
                                _bytecode_result(
                                    contract_address,
                                    contract_name,
                                    status="allowed",
                                    match=False,
                                    matched_rule=any_rule,
                                    matched_facets=["any"],
                                )
                            )
                        else:
                            logger.error(str(exc))
                            bytecode_stats.append(
                                _bytecode_result(
                                    contract_address,
                                    contract_name,
                                    status="failed",
                                    match=False,
                                    error=str(exc),
                                )
                            )
            except BaseCustomException as custom_exc:
                # A contract that cannot be checked must not hide the results of
                # the others: record it and go on. main() decides the exit code.
                logger.error(
                    f"{contract_name} ({contract_address}) not checked", str(custom_exc)
                )
                logger.log(traceback.format_exc())
                contract_errors.append(
                    {
                        "contract_address": contract_address,
                        "contract_name": contract_name,
                        "error": str(custom_exc),
                    }
                )
    except KeyboardInterrupt:
        logger.info("Keyboard interrupt by user")
        interrupted = True
    except Exception as exc:
        # Hand the exception back with the results collected so far, so a fatal
        # error on one contract does not discard verified diffs of the others.
        error = exc

    return {
        "source_stats": source_stats,
        "bytecode_stats": bytecode_stats,
        "contract_errors": contract_errors,
        "remote_chain_id": remote_chain_id,
        "explorer_chain_id": explorer_chain_id,
        "fail_on_contract_errors": fail_on_contract_errors,
        "config_path": path,
        "matched_count": matched_count,
        "interrupted": interrupted,
        "error": error,
    }


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--version",
        "-V",
        action="store_true",
        help="Display version information",
    )
    parser.add_argument(
        "path",
        nargs="?",
        default=None,
        help="Path to config or directory with configs",
    )
    parser.add_argument(
        "--yes",
        "-Y",
        help="If set don't ask for input before validating each contract",
        action="store_true",
    )
    parser.add_argument(
        "--support-brownie",
        help="Support recursive retrieving for contracts. It may be useful for contracts whose sources have been verified by the brownie tooling, which automatically replaces relative paths to contracts in imports with plain contract names.",
        action=argparse.BooleanOptionalAction,
    )
    parser.add_argument(
        "--skip-binary-comparison",
        "-S",
        help="Skip binary bytecode comparison (enabled by default)",
        action="store_true",
    )
    parser.add_argument(
        "--cache-explorer",
        "-E",
        help="Cache contract sources from blockchain explorers to avoid re-fetching on repeated runs",
        action="store_true",
    )
    parser.add_argument(
        "--cache-github",
        "-G",
        help="Cache files retrieved from GitHub to avoid re-fetching on repeated runs",
        action="store_true",
    )
    parser.add_argument(
        "--log-level",
        choices=["info", "okay", "warn", "error"],
        default="info",
        help="Set log level (default: info). Use 'warn' or 'error' to reduce output.",
    )
    parser.add_argument(
        "--quiet",
        "-Q",
        help="Hide info messages, show okay/warn/error (shorthand for --log-level okay)",
        action="store_true",
    )
    parser.add_argument(
        "--json",
        "-J",
        help="Print a single JSON report to stdout instead of human-readable logs (implies --yes). Logs are still written to digest/<timestamp>/logs.txt. Format: docs/json-output.md",
        action="store_true",
    )
    parser.add_argument(
        "--contract",
        "-C",
        dest="contract_filter",
        action="append",
        default=[],
        help="Only check specific contract address (0x...). Can be passed multiple times.",
    )
    return parser.parse_args()


def print_final_summary(
    all_results: list[dict],
    enable_source_comparison: bool,
    enable_binary_comparison: bool,
) -> None:
    logger.divider()
    logger.divider()
    logger.info("=" * 80)
    logger.info("FINAL SUMMARY")
    logger.info("=" * 80)

    if enable_source_comparison:
        _print_source_summary(all_results)

    if enable_binary_comparison:
        _print_bytecode_summary(all_results)

    _print_contract_errors(all_results)
    _print_allowlist_suggestions(all_results)

    logger.divider()
    logger.info("=" * 80)


def _collect_config_paths(path: str | None) -> list[str]:
    supported_extensions = (".json", ".yaml", ".yml")

    if path is None:
        config_path = next(
            (
                candidate
                for candidate in ("config.json", "config.yaml", "config.yml")
                if os.path.isfile(candidate)
            ),
            None,
        )
        if config_path is None:
            error_msg = (
                "No config file found. Create config.json or config.yaml in the current "
                "directory, or pass a path as the first argument."
            )
            logger.error(error_msg)
            raise FileNotFoundError(error_msg)
        return [config_path]
    if os.path.isfile(path):
        return [path]
    if os.path.isdir(path):
        config_paths = [
            os.path.join(path, filename)
            for filename in sorted(os.listdir(path))
            if os.path.isfile(os.path.join(path, filename))
            and filename.lower().endswith(supported_extensions)
        ]
        if not config_paths:
            error_msg = (
                f"No config files found directly in {path}. Discovery is not "
                "recursive; pass a nested directory or a config file instead."
            )
            logger.error(error_msg)
            raise FileNotFoundError(error_msg)
        return config_paths
    error_msg = f"Specified config path {path} not found"
    logger.error(error_msg)
    raise FileNotFoundError(error_msg)


def _compact(mapping: dict) -> dict:
    """Drop keys whose value is None or an empty list so reports stay short."""
    return {
        key: value
        for key, value in mapping.items()
        if value is not None and value != []
    }


def _json_counts(all_results: list[dict], key: str) -> dict | None:
    stats = [stat for result in all_results for stat in result[key]]
    if not stats:
        return None
    return {
        "total": len(stats),
        "exact": sum(stat["status"] == "exact" for stat in stats),
        "allowed": sum(stat["status"] == "allowed" for stat in stats),
        "failed": sum(stat["status"] == "failed" for stat in stats),
    }


def _json_rule_fields(stat: dict) -> dict:
    rule = stat["matched_rule"] or {}
    return {
        "facets": stat["matched_facets"],
        "reason": rule.get("reason"),
        "suggested_rule": stat["suggestion_entry"],
    }


def _json_source_entry(stat: dict) -> dict:
    diffs = [
        _compact(
            {
                "path": file_result["path"],
                "missing": True if not file_result["file_found"] else None,
                "report": file_result["diff_report_filename"],
                "hunks": file_result["hunks"],
            }
        )
        for file_result in stat["files"]
        if file_result["hunks"] or not file_result["file_found"]
    ]
    missing = stat["files_count"] - stat["files_found"]
    return _compact(
        {
            "status": stat["status"],
            "files": stat["files_count"],
            "missing": missing or None,
            "with_diffs": stat["files_with_diffs"] or None,
            "diffs": diffs,
            **_json_rule_fields(stat),
        }
    )


def _json_bytecode_entry(stat: dict) -> dict:
    return _compact(
        {
            "status": stat["status"],
            "uncovered": stat["uncovered"],
            "error": stat["error"],
            **_json_rule_fields(stat),
        }
    )


def build_json_report(
    all_results: list[dict],
    *,
    exit_code: int,
    error: str | None,
    duration_seconds: float,
) -> dict:
    contracts: list[dict] = []
    for result in all_results:
        by_address: dict[str, dict] = {}

        def entry(address: str, name: str) -> dict:
            return by_address.setdefault(
                address,
                {"config": result["config_path"], "address": address, "name": name},
            )

        for stat in result["source_stats"]:
            entry(stat["contract_address"], stat["contract_name"])["source"] = (
                _json_source_entry(stat)
            )
        for stat in result["bytecode_stats"]:
            entry(stat["contract_address"], stat["contract_name"])["bytecode"] = (
                _json_bytecode_entry(stat)
            )
        for failure in result["contract_errors"]:
            entry(failure["contract_address"], failure["contract_name"])["error"] = (
                failure["error"]
            )
        contracts.extend(by_address.values())

    contract_error_count = sum(len(r["contract_errors"]) for r in all_results)
    if error is not None or contract_error_count:
        status = "error"
    elif exit_code:
        status = "failed"
    else:
        status = "passed"

    # "summary" and "contracts" are always present so consumers can rely on them.
    return {
        "status": status,
        "exit_code": exit_code,
        **({"error": error} if error is not None else {}),
        "duration_seconds": round(duration_seconds, 3),
        "log_file": LOGS_PATH,
        "summary": _compact(
            {
                "source": _json_counts(all_results, "source_stats"),
                "bytecode": _json_counts(all_results, "bytecode_stats"),
                "contract_errors": contract_error_count or None,
            }
        ),
        "contracts": contracts,
        "configs": [
            _compact(
                {
                    "config": result["config_path"],
                    "remote_chain_id": result.get("remote_chain_id"),
                    "explorer_chain_id": result.get("explorer_chain_id"),
                }
            )
            for result in all_results
        ],
    }


def main() -> None:
    load_dotenv()
    args = parse_arguments()
    if args.quiet:
        logger.set_level("okay")
    else:
        logger.set_level(args.log_level)
    if args.json:
        logger.stdout_enabled = False

    if args.version:
        print(f"Diffyscan {__version__}")
        return

    logger.info("Welcome to Diffyscan!")
    logger.divider()

    enable_binary_comparison = not args.skip_binary_comparison
    all_results: list[dict] = []
    error: str | None = None

    try:
        for config_path in _collect_config_paths(args.path):
            result = process_config(
                config_path,
                args.support_brownie,
                enable_binary_comparison,
                args.cache_explorer,
                args.cache_github,
                args.yes or args.json,
                args.contract_filter,
            )
            all_results.append(result)
            if result["interrupted"]:
                # Partial results must never read as a verified run
                error = "KeyboardInterrupt: run interrupted by user"
                break
            if result["error"] is not None:
                raise result["error"]
    except KeyboardInterrupt:
        # Ctrl+C outside process_config (e.g. while loading a config)
        if not args.json:
            raise
        error = "KeyboardInterrupt: run interrupted by user"
    except Exception as exc:
        # In JSON mode the report must still reach stdout; keep the traceback on stderr.
        if not args.json:
            raise
        traceback.print_exc()
        error = f"{type(exc).__name__}: {exc}"

    # A run that checked no contracts must never read as a verified run
    nothing_checked = (
        error is None and sum(r["matched_count"] for r in all_results) == 0
    )
    if nothing_checked:
        if args.contract_filter:
            logger.error(
                "No contracts matched the --contract filter",
                ", ".join(args.contract_filter),
            )
        else:
            logger.error("No contracts to check in the given configs")
        if not args.json:
            sys.exit(1)

    execution_time = time.time() - START_TIME
    enable_source_comparison = any(result["source_stats"] for result in all_results)

    if error is None and not nothing_checked:
        print_final_summary(
            all_results, enable_source_comparison, enable_binary_comparison
        )

    source_failures = sum(
        stat["status"] == "failed"
        for result in all_results
        for stat in result["source_stats"]
    )
    bytecode_failures = sum(
        stat["status"] == "failed"
        for result in all_results
        for stat in result["bytecode_stats"]
    )

    logger.okay(f"Done in {round(execution_time, 3)}s ✨" + " " * 100)

    not_checked = sum(
        len(result["contract_errors"])
        for result in all_results
        if result.get("fail_on_contract_errors", True)
    )

    exit_code = 0
    if error is not None or nothing_checked:
        exit_code = 1
    elif source_failures + bytecode_failures + not_checked > 0:
        logger.error(
            "Exiting with non-zero code due to unallowed diffs or contracts not checked",
            f"source={source_failures}, bytecode={bytecode_failures}, "
            f"not_checked={not_checked}",
        )
        exit_code = 1

    if args.json:
        report = build_json_report(
            all_results,
            exit_code=exit_code,
            error=error,
            duration_seconds=execution_time,
        )
        print(json.dumps(report, indent=2, default=str))

    sys.exit(exit_code)


def is_standard_json_contract(source_files: dict) -> bool:
    keys = list(source_files)
    if len(keys) != 1:
        return True
    first_key = keys[0]
    return ".sol" in first_key or "/" in first_key


def _log_allowed_diff(diff_kind: str, contract_label: str, evaluation: dict) -> None:
    matched_rule = evaluation["matched_rule"] or {}
    facets = ", ".join(evaluation["matched_facets"])
    logger.warn(f"Allowed {diff_kind} diff", contract_label)
    logger.warn("Matched allowlist rule", matched_rule.get("reason"))
    if facets:
        logger.okay("Matched facets", facets)
    if matched_rule.get("any"):
        logger.warn(
            "Blanket allowlist matched",
            "consider replacing it with granular allowed_diffs rules",
        )


def _log_uncovered_source_diff(source_result: dict) -> None:
    logger.warn(
        "Source diff is not covered by allowlist",
        source_result["contract_address"],
    )
    for summary in summarize_source_uncovered_hunks(source_result):
        logger.warn("Uncovered source hunk", summary)


def _log_uncovered_bytecode_diff(analysis: dict) -> None:
    for summary in summarize_bytecode_uncovered(analysis):
        logger.warn("Uncovered bytecode diff", summary)
    for observed in analysis["immutable_observations"]:
        if observed["differs"]:
            logger.warn(
                "Observed immutable value",
                f"offset={observed['offset']} value={observed['remote_value']}",
            )


def _constructor_rule_cache_key(rule: dict) -> str:
    if "constructor_calldata" in rule:
        return f"constructor_calldata:{rule['constructor_calldata']}"
    return "constructor_args:" + json.dumps(rule["constructor_args"], sort_keys=True)


def _find_any_rule(rules: list[dict]) -> dict | None:
    return next((rule for rule in rules if rule.get("any")), None)


def _build_constructor_override_binary_config(
    contract_address: str,
    rule: dict,
) -> dict:
    if "constructor_calldata" in rule:
        return {
            "constructor_calldata": {contract_address: rule["constructor_calldata"]}
        }
    return {"constructor_args": {contract_address: rule["constructor_args"]}}


def _print_source_summary(all_results: list[dict]) -> None:
    source_stats = [
        stat for result in all_results for stat in result.get("source_stats", [])
    ]
    total_contracts = len(source_stats)
    exact_matches = sum(stat["status"] == "exact" for stat in source_stats)
    allowed_diffs = sum(stat["status"] == "allowed" for stat in source_stats)
    failed_diffs = [stat for stat in source_stats if stat["status"] == "failed"]
    total_files_with_diffs = sum(stat["files_with_diffs"] for stat in source_stats)

    logger.divider()
    logger.info("SOURCE CODE COMPARISON SUMMARY:")
    logger.okay(f"Total contracts analyzed: {total_contracts}")
    logger.okay(f"Exact matches: {exact_matches}")
    logger.okay(f"Allowed diffs: {allowed_diffs}")
    logger.okay(f"Failures: {len(failed_diffs)}")
    logger.okay(f"Total files with non-zero diffs: {total_files_with_diffs}")

    if failed_diffs:
        logger.divider()
        logger.warn("Contracts with uncovered source code differences:")
        for stat in failed_diffs:
            logger.warn(
                f"  • {stat['contract_name']} ({stat['contract_address']}): "
                f"{stat['files_with_diffs']} file(s) with diffs"
            )


def _print_bytecode_summary(all_results: list[dict]) -> None:
    bytecode_stats = [
        stat for result in all_results for stat in result.get("bytecode_stats", [])
    ]
    total_contracts = len(bytecode_stats)
    exact_matches = sum(stat["status"] == "exact" for stat in bytecode_stats)
    allowed_diffs = sum(stat["status"] == "allowed" for stat in bytecode_stats)
    failed_diffs = [stat for stat in bytecode_stats if stat["status"] == "failed"]

    logger.divider()
    logger.info("BYTECODE COMPARISON SUMMARY:")
    logger.okay(f"Total contracts analyzed: {total_contracts}")
    logger.okay(f"Exact matches: {exact_matches}")
    logger.okay(f"Allowed diffs: {allowed_diffs}")
    logger.okay(f"Failures: {len(failed_diffs)}")

    if failed_diffs:
        logger.divider()
        logger.warn("Contracts with uncovered bytecode differences:")
        for stat in failed_diffs:
            logger.warn(f"  • {stat['contract_name']} ({stat['contract_address']})")


def _print_contract_errors(all_results: list[dict]) -> None:
    errors = [error for result in all_results for error in result["contract_errors"]]
    if not errors:
        return
    logger.divider()
    logger.error("CONTRACTS NOT CHECKED", len(errors))
    for error in errors:
        logger.error(
            f"  • {error['contract_name']} ({error['contract_address']})",
            error["error"],
        )


def _print_allowlist_suggestions(all_results: list[dict]) -> None:
    grouped: dict[str, list[dict]] = {}

    for result in all_results:
        config_path = result["config_path"]

        for diff_kind, key in (
            ("source", "source_stats"),
            ("bytecode", "bytecode_stats"),
        ):
            for stat in result[key]:
                if not stat.get("suggestion_entry"):
                    continue
                grouped.setdefault(config_path, []).append(
                    {
                        "kind": diff_kind,
                        "address": stat["contract_address"],
                        "contract_name": stat["contract_name"],
                        "entry": stat["suggestion_entry"],
                    }
                )

    if not grouped:
        return

    logger.divider()
    logger.warn("ALLOWLIST SUGGESTIONS:")
    for config_path, suggestions in grouped.items():
        logger.warn("Config", config_path)
        for suggestion in suggestions:
            logger.warn(
                f"{suggestion['kind'].capitalize()} suggestion",
                f"{suggestion['contract_name']} ({suggestion['address']})",
            )
            snippet = render_suggestion_snippet(
                config_path,
                suggestion["kind"],
                suggestion["address"],
                suggestion["entry"],
            )
            logger.info(snippet)
            logger.divider()


if __name__ == "__main__":
    main()
