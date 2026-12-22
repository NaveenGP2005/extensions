"""Contract checks for the MCP tool-server extension."""

import unittest
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = ROOT.parents[2]
DEFINITION = ROOT / "releases/0.1.0/runtimeconditions.extension.yaml"
EXTENSION_ID = (
    "https://runtimeconditions.io/extensions/rc/mcp/0.1.0/"
    "runtimeconditions.extension.yaml"
)


class McpExtensionTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(DEFINITION.is_file(), "MCP release is missing")
        self.definition = yaml.safe_load(DEFINITION.read_text(encoding="utf-8"))

    def validator(self, schema_id="tool-server-streamable-http"):
        matching = [
            entry
            for entry in self.definition["spec"]["schemas"]
            if entry["id"] == schema_id
        ]
        self.assertEqual(len(matching), 1)
        return Draft202012Validator(matching[0]["schema"])

    def assert_valid(self, interface):
        condition = {"kind": "rc.tool_server", "interface": interface}
        self.assertEqual(list(self.validator().iter_errors(condition)), [])

    def assert_invalid(self, interface):
        condition = {"kind": "rc.tool_server", "interface": interface}
        self.assertTrue(list(self.validator().iter_errors(condition)))

    def test_release_identity_and_package_registration(self):
        self.assertEqual(self.definition["metadata"]["id"], EXTENSION_ID)
        self.assertEqual(self.definition["metadata"]["version"], "0.1.0")
        self.assertEqual(
            [entry["name"] for entry in self.definition["spec"]["kinds"]],
            ["rc.tool_server"],
        )
        self.assertEqual(
            [entry["name"] for entry in self.definition["spec"]["interfaceTypes"]],
            ["streamable_http"],
        )
        packages = yaml.safe_load(
            (REPOSITORY / "tooling/extension-bindings/packages.yaml").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(packages["packages"]["mcp"]["rootExtension"], EXTENSION_ID)

    def test_server_only_condition_is_valid(self):
        self.assert_valid(
            {"type": "streamable_http", "server": "io.example/search"}
        )

    def test_complete_condition_and_auth_modes_are_valid(self):
        for auth in ("none", "oauth", "bearer"):
            with self.subTest(auth=auth):
                self.assert_valid(
                    {
                        "type": "streamable_http",
                        "server": "io.example/search",
                        "tools": ["search", "fetch"],
                        "auth": auth,
                    }
                )

    def test_required_and_typed_fields_are_checked(self):
        base = {"type": "streamable_http", "server": "io.example/search"}
        self.assert_invalid({"type": "streamable_http"})
        self.assert_invalid({**base, "server": 42})
        self.assert_invalid({**base, "tools": "search"})
        self.assert_invalid({**base, "tools": ["search", 42]})
        self.assert_invalid({**base, "auth": "basic"})
        self.assert_invalid({**base, "auth": False})

    def test_registry_server_names(self):
        for server in ("a/b", "a/" + "b" * 198, "io.example/search-tool_1"):
            with self.subTest(valid=server):
                self.assert_valid({"type": "streamable_http", "server": server})
        for server in ("", "a", "no-slash", "https://example.com/mcp", "a/" + "b" * 199):
            with self.subTest(invalid=server):
                self.assert_invalid({"type": "streamable_http", "server": server})

    def test_tool_names_and_allowlist(self):
        base = {"type": "streamable_http", "server": "io.example/search"}
        self.assert_valid(base)
        self.assert_valid({**base, "tools": ["a", "a" * 128, "tool.name_1-2"]})
        for tools in ([], ["search", "search"], [""], ["bad name"], ["a" * 129]):
            with self.subTest(tools=tools):
                self.assert_invalid({**base, "tools": tools})

    def test_names_reject_line_terminators(self):
        interface = {"type": "streamable_http", "server": "a/b"}
        config_validator = self.validator("tool-server-streamable-http-configuration")
        for separator in ("\n", "\r", "\r\n", "\u2028", "\u2029"):
            for server in ("a/b" + separator, "a/" + separator + "b"):
                with self.subTest(server=repr(server)):
                    self.assert_invalid({**interface, "server": server})
            for tool in ("tool" + separator, "to" + separator + "ol"):
                with self.subTest(tool=repr(tool)):
                    self.assert_invalid({**interface, "tools": [tool]})
            for name in ("MCP_URL" + separator, "MCP" + separator + "_URL"):
                with self.subTest(env_name=repr(name)):
                    condition = {"configuration": {"env": [{"property": "url", "name": name}]}}
                    self.assertFalse(config_validator.is_valid(condition))
        for name in ("A", "_MCP_URL9"):
            with self.subTest(valid_env_name=name):
                condition = {"configuration": {"env": [{"property": "url", "name": name}]}}
                self.assertTrue(config_validator.is_valid(condition))

    def test_wrong_kind_and_interface_type(self):
        validator = self.validator()
        for condition in (
            {"kind": "rc.other", "interface": {"type": "streamable_http", "server": "a/b"}},
            {"kind": "rc.tool_server", "interface": {"type": "other", "server": "a/b"}},
        ):
            with self.subTest(condition=condition):
                self.assertFalse(validator.is_valid(condition))

    def test_metadata_matches_interface_schema(self):
        spec = self.definition["spec"]
        schema = self.validator().schema["properties"]["interface"]["properties"]
        fields = {
            field["name"] for field in spec["interfaceFields"]
            if field["targetKind"] == "rc.tool_server"
            and field["targetType"] == "streamable_http"
        }
        self.assertEqual(fields, set(schema) - {"type"})
        auth = next(field for field in spec["fieldValues"] if field["field"] == "interface.auth")
        self.assertEqual(set(auth["values"]), set(schema["auth"]["enum"]))
        self.assertEqual(set(auth["valueDescriptions"]), set(auth["values"]))

    def test_optional_configuration_and_sensitive_token(self):
        validator = self.validator("tool-server-streamable-http-configuration")
        url = {"property": "url", "name": "SEARCH_MCP_URL"}
        token = {"property": "token", "name": "SEARCH_MCP_TOKEN", "sensitive": True}
        self.assertTrue(validator.is_valid({}))
        for config in (
            {"env": [url, token]},
            {"alternatives": [{"env": [url]}, {"env": [token]}]},
        ):
            with self.subTest(valid=config):
                self.assertTrue(validator.is_valid({"configuration": config}))
        for config in (
            {"env": [{"property": "token", "name": "TOKEN"}]},
            {"env": [{"property": "token", "name": "TOKEN", "sensitive": False}]},
            {"env": [{"property": "url", "name": "bad-name"}]},
            {"env": []},
            {"alternatives": [{"env": [url]}]},
            {"env": [url], "alternatives": [{"env": [url]}, {"env": [token]}]},
        ):
            with self.subTest(invalid=config):
                self.assertFalse(validator.is_valid({"configuration": config}))

    def test_configuration_metadata_matches_schema(self):
        spec = self.definition["spec"]
        declarations = [field for field in spec["conditionFields"] if field["name"] == "configuration"]
        self.assertEqual(len(declarations), 1)
        self.assertIn("rc.tool_server", declarations[0]["appliesToKinds"])
        self.assertIn("streamable_http", declarations[0]["appliesToInterfaceTypes"])
        schema = self.validator("tool-server-streamable-http-configuration").schema
        expected = set(schema["$defs"]["envInput"]["properties"]["property"]["enum"])
        for path in ("configuration.env[].property", "configuration.alternatives[].env[].property"):
            field = next(item for item in spec["fieldValues"] if item["field"] == path)
            self.assertEqual(set(field["values"]), expected)
            self.assertEqual(set(field["valueDescriptions"]), expected)

    def test_profile_example_uses_the_release_schema(self):
        profile = yaml.safe_load(
            (ROOT / "examples/streamable-http-profile.yaml").read_text(
                encoding="utf-8"
            )
        )
        self.assertIn(f"{EXTENSION_ID}:0.1.0", profile["extensions"])
        self.assertEqual(len(profile["conditions"]), 1)
        condition = profile["conditions"][0]
        self.assertEqual(condition["name"], "search-server")
        self.assertEqual(list(self.validator().iter_errors(condition)), [])
        self.assertEqual(
            list(self.validator("tool-server-streamable-http-configuration").iter_errors(condition)),
            [],
        )


if __name__ == "__main__":
    unittest.main()
