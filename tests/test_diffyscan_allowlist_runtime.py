import pytest

import diffyscan.diffyscan as runner
from diffyscan.utils.custom_exceptions import CompileError, DeploymentSimulationError

ADDR = "0x0000000000000000000000000000000000000001"


def _config_with_any_rule() -> dict:
    return {
        "contracts": {ADDR: "Test"},
        "explorer_hostname": "api.etherscan.io",
        "source_comparison": False,
        "allowed_diffs": {
            "bytecode": {
                ADDR: [
                    {
                        "reason": "simulation cannot be reproduced",
                        "any": True,
                    }
                ]
            }
        },
    }


def _stub_process_config_dependencies(monkeypatch, config: dict) -> None:
    monkeypatch.setattr(runner, "load_config", lambda path: config)
    monkeypatch.setattr(runner, "_load_explorer_token", lambda cfg: "explorer-token")
    monkeypatch.setattr(runner, "load_env", lambda *args, **kwargs: "github-token")
    monkeypatch.setattr(runner, "_setup_binary_comparison", lambda cfg: "rpc-url")
    monkeypatch.setattr(runner, "get_chain_id", lambda rpc_url: 1)
    monkeypatch.setattr(
        runner,
        "get_contract_from_explorer",
        lambda *args, **kwargs: {"name": "Test", "solcInput": {"sources": {}}},
    )


def test_any_rule_does_not_suppress_compile_errors(monkeypatch):
    config = _config_with_any_rule()
    _stub_process_config_dependencies(monkeypatch, config)
    monkeypatch.setattr(
        runner,
        "run_bytecode_diff",
        lambda *args, **kwargs: (_ for _ in ()).throw(CompileError("boom")),
    )

    result = runner.process_config(
        "config.json",
        recursive_parsing=False,
        enable_binary_comparison=True,
        cache_explorer=False,
        cache_github=False,
        skip_user_input=True,
    )

    assert result["bytecode_stats"] == [
        {
            "contract_address": ADDR,
            "contract_name": "Test",
            "status": "failed",
            "match": False,
            "has_diff": True,
            "matched_rule": None,
            "matched_facets": [],
            "suggestion_entry": None,
            "uncovered": [],
            "error": "Failed to compile contract: boom",
        }
    ]


def test_any_rule_can_suppress_deployment_simulation_errors(monkeypatch):
    config = _config_with_any_rule()
    _stub_process_config_dependencies(monkeypatch, config)
    monkeypatch.setattr(
        runner,
        "run_bytecode_diff",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            DeploymentSimulationError("eth_call reverted")
        ),
    )

    result = runner.process_config(
        "config.json",
        recursive_parsing=False,
        enable_binary_comparison=True,
        cache_explorer=False,
        cache_github=False,
        skip_user_input=True,
    )

    assert result["bytecode_stats"][0]["status"] == "allowed"
    assert (
        result["bytecode_stats"][0]["matched_rule"]
        == config["allowed_diffs"]["bytecode"][ADDR][0]
    )
    assert result["bytecode_stats"][0]["matched_facets"] == ["any"]


def test_process_config_keeps_results_when_a_later_contract_fails(monkeypatch):
    second = "0x0000000000000000000000000000000000000002"
    config = _config_with_any_rule()
    config["contracts"] = {ADDR: "Test", second: "Broken"}
    _stub_process_config_dependencies(monkeypatch, config)

    def explorer(token, hostname, address, *args, **kwargs):
        if address == second:
            raise RuntimeError("unexpected explorer failure")
        return {"name": "Test", "solcInput": {"sources": {}}}

    monkeypatch.setattr(runner, "get_contract_from_explorer", explorer)
    monkeypatch.setattr(
        runner,
        "run_bytecode_diff",
        lambda address, name, *args, **kwargs: {
            "contract_address": address,
            "contract_name": name,
            "status": "exact",
        },
    )

    result = runner.process_config(
        "config.json",
        recursive_parsing=False,
        enable_binary_comparison=True,
        cache_explorer=False,
        cache_github=False,
        skip_user_input=True,
    )

    assert [stat["contract_address"] for stat in result["bytecode_stats"]] == [ADDR]
    assert str(result["error"]) == "unexpected explorer failure"


def test_process_config_normalizes_explorer_chain_id(monkeypatch):
    config = {
        "contracts": {ADDR: "Test"},
        "explorer_hostname": "api.etherscan.io",
        "explorer_chain_id": "1",
        "source_comparison": True,
    }
    captured = {}
    _stub_process_config_dependencies(monkeypatch, config)
    monkeypatch.setattr(runner, "run_source_diff", lambda *args: {})

    def fake_get_contract_from_explorer(
        token,
        explorer_hostname,
        contract_address,
        contract_name_from_config,
        chain_id=None,
        use_cache: bool = False,
    ):
        captured["explorer_chain_id"] = chain_id
        return {"name": "Test", "solcInput": {"sources": {}}}

    monkeypatch.setattr(
        runner,
        "get_contract_from_explorer",
        fake_get_contract_from_explorer,
    )

    runner.process_config(
        "config.json",
        recursive_parsing=False,
        enable_binary_comparison=False,
        cache_explorer=False,
        cache_github=False,
        skip_user_input=True,
    )

    assert captured["explorer_chain_id"] == 1


def test_process_config_resolves_explorer_hostname_from_env(monkeypatch):
    config = {
        "contracts": {ADDR: "Test"},
        "explorer_hostname_env_var": "EXPLORER_API_HOSTNAME",
        "source_comparison": True,
    }
    captured = {}
    _stub_process_config_dependencies(monkeypatch, config)
    monkeypatch.setattr(runner, "run_source_diff", lambda *args: {})

    def fake_load_env(variable_name, **kwargs):
        return {
            "GITHUB_API_TOKEN": "github-token",
            "EXPLORER_API_HOSTNAME": "api.example.com",
        }[variable_name]

    def fake_get_contract_from_explorer(token, explorer_hostname, *args, **kwargs):
        captured["explorer_hostname"] = explorer_hostname
        return {"name": "Test", "solcInput": {"sources": {}}}

    monkeypatch.setattr(runner, "load_env", fake_load_env)
    monkeypatch.setattr(
        runner,
        "get_contract_from_explorer",
        fake_get_contract_from_explorer,
    )

    runner.process_config(
        "config.json",
        recursive_parsing=False,
        enable_binary_comparison=False,
        cache_explorer=False,
        cache_github=False,
        skip_user_input=True,
    )

    assert captured["explorer_hostname"] == "api.example.com"
    assert config["explorer_hostname"] == "api.example.com"


def test_constructor_override_simulation_uses_deployment_gas_limit(monkeypatch):
    config = {
        "bytecode_comparison": {},
        "deployment_gas_limit": 12345,
    }
    base_analysis = {
        "exact_match": False,
        "runtime_mismatch_ranges": [{"offset": 0, "length": 1, "immutable": False}],
        "metadata_mismatch": False,
        "string_literal_mismatch": False,
        "length_mismatch": False,
        "immutable_regions": {},
        "remote_runtime_bytecode": "0x02",
        "immutable_observations": [],
    }
    override_analysis = {
        **base_analysis,
        "exact_match": True,
        "runtime_mismatch_ranges": [],
    }
    analyses = [base_analysis, override_analysis]
    simulate_calls = []

    monkeypatch.setattr(
        runner,
        "_build_github_solc_input",
        lambda *args, **kwargs: ({"sources": {}}, []),
    )
    monkeypatch.setattr(
        runner,
        "compile_contract_from_explorer",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr(
        runner,
        "parse_compiled_contract",
        lambda compiled: ("0x60", "0xcompiled", {}),
    )
    monkeypatch.setattr(runner, "get_bytecode_from_node", lambda *args: "0xremote")
    monkeypatch.setattr(runner, "get_calldata", lambda *args, **kwargs: "0x00")

    def fake_simulate_deployment(data, rpc_url, **kwargs):
        simulate_calls.append(kwargs)
        return "0xbase" if len(simulate_calls) == 1 else "0xoverride"

    monkeypatch.setattr(runner, "simulate_deployment", fake_simulate_deployment)
    monkeypatch.setattr(
        runner,
        "analyze_bytecode_diff",
        lambda *args, **kwargs: analyses.pop(0),
    )

    result = runner.run_bytecode_diff(
        ADDR,
        "Test",
        {"solcInput": {"sources": {}}},
        config,
        github_api_token="github-token",
        recursive_parsing=False,
        cache_github=False,
        remote_rpc_url="rpc-url",
        allowed_rules=[{"reason": "alternate constructor", "constructor_args": [1]}],
    )

    assert result["status"] == "allowed"
    assert result["matched_facets"] == ["exact_match", "constructor_args"]
    assert [call["gas_limit"] for call in simulate_calls] == [12345, 12345]


def _fetcher(monkeypatch, content_by_path):
    calls = []

    def fake_fetch(path_to_file, *args, **kwargs):
        calls.append(path_to_file)
        return content_by_path.get(path_to_file)

    monkeypatch.setattr(runner, "_fetch_github_source", fake_fetch)
    return calls


def test_extra_sources_are_added_to_github_compilation(monkeypatch):
    monkeypatch.setattr(
        runner, "get_solc_sources", lambda solc_input: ["A.sol", "B.sol"]
    )
    calls = _fetcher(monkeypatch, {"A.sol": "a", "B.sol": "b", "C.sol": "c"})

    solc_input, missing = runner._build_github_solc_input(
        {"solcInput": {"sources": {}}},
        {},
        "github-token",
        False,
        False,
        ["C.sol"],
    )

    assert missing == []
    assert set(solc_input["sources"]) == {"A.sol", "B.sol", "C.sol"}
    assert "C.sol" in calls


def test_flat_explorer_source_is_fetched_with_sol_extension(monkeypatch):
    monkeypatch.setattr(runner, "get_solc_sources", lambda solc_input: ["Proxy"])
    calls = _fetcher(monkeypatch, {"Proxy.sol": "contract Proxy {}"})

    solc_input, missing = runner._build_github_solc_input(
        {"solcInput": {}}, {}, "github-token", False, False
    )

    assert calls == ["Proxy.sol"]
    assert missing == []
    assert solc_input["sources"] == {"Proxy": {"content": "contract Proxy {}"}}


@pytest.mark.parametrize(
    ("sources", "extras", "expected_paths"),
    [
        (["Main.sol", "Types"], [], ["Main.sol", "Types"]),
        (["Main.sol"], ["Types"], ["Main.sol", "Types"]),
        (["Main"], ["Types"], ["Main.sol", "Types"]),
        (["Types"], [], ["Types"]),
    ],
)
def test_bytecode_keeps_literal_paths(monkeypatch, sources, extras, expected_paths):
    contract = {"name": "Main", "solcInput": {"sources": {p: {} for p in sources}}}
    calls = _fetcher(
        monkeypatch, {"Main.sol": "main", "Types": "literal", "Types.sol": "other"}
    )

    solc_input, missing = runner._build_github_solc_input(
        contract, {}, "github-token", False, False, extras
    )

    assert calls == expected_paths
    assert missing == []
    assert solc_input["sources"]["Types"] == {"content": "literal"}


def test_extra_source_already_in_explorer_list_is_not_fetched_twice(monkeypatch):
    monkeypatch.setattr(runner, "get_solc_sources", lambda solc_input: ["A.sol"])
    calls = _fetcher(monkeypatch, {"A.sol": "a"})

    solc_input, missing = runner._build_github_solc_input(
        {"solcInput": {}}, {}, "github-token", False, False, ["A.sol"]
    )

    assert calls == ["A.sol"]
    assert set(solc_input["sources"]) == {"A.sol"}


def test_missing_extra_source_is_reported(monkeypatch):
    monkeypatch.setattr(runner, "get_solc_sources", lambda solc_input: ["A.sol"])
    _fetcher(monkeypatch, {"A.sol": "a"})  # "C.sol" returns None -> missing

    _, missing = runner._build_github_solc_input(
        {"solcInput": {}}, {}, "github-token", False, False, ["C.sol"]
    )

    assert missing == ["C.sol"]


def test_process_config_returns_the_chain_ids_it_read(monkeypatch):
    config = {**_config_with_any_rule(), "explorer_chain_id": 10}
    _stub_process_config_dependencies(monkeypatch, config)
    monkeypatch.setattr(
        runner,
        "run_bytecode_diff",
        lambda address, name, *args: runner._bytecode_result(
            address, name, status="exact", match=True, has_diff=False
        ),
    )

    result = runner.process_config(
        "config.json",
        recursive_parsing=False,
        enable_binary_comparison=True,
        cache_explorer=False,
        cache_github=False,
        skip_user_input=True,
    )

    assert (result["remote_chain_id"], result["explorer_chain_id"]) == (1, 10)


def test_process_config_keeps_the_explorer_chain_id_when_the_rpc_fails(monkeypatch):
    config = {**_config_with_any_rule(), "explorer_chain_id": 10}
    _stub_process_config_dependencies(monkeypatch, config)

    def rpc_down(rpc_url):
        raise RuntimeError("rpc down")

    monkeypatch.setattr(runner, "get_chain_id", rpc_down)

    result = runner.process_config(
        "config.json",
        recursive_parsing=False,
        enable_binary_comparison=True,
        cache_explorer=False,
        cache_github=False,
        skip_user_input=True,
    )

    assert isinstance(result["error"], RuntimeError)
    assert (result["remote_chain_id"], result["explorer_chain_id"]) == (None, 10)
