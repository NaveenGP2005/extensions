"""Contract checks for the first object storage extension release."""

import sys
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator
from markdown_it import MarkdownIt

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[2]
RELEASE = ROOT / "releases/0.1.0/runtimeconditions.extension.yaml"
SCHEMAS = REPO / "tooling/extension-bindings/model"
KIND = "rc.object_storage"
EXTENSION_ID = (
    "https://runtimeconditions.io/extensions/rc/object-storage/0.1.0/"
    "runtimeconditions.extension.yaml"
)
ALL_TYPES = ["s3_compatible", "gcs", "azure_blob", "any"]
CONCRETE_TYPES = [name for name in ALL_TYPES if name != "any"]
ACCESS_VALUES = ["read", "write", "delete", "list"]
ENV_PROPERTIES = [
    "bucket", "endpoint", "region", "pathStyle", "accessKey", "secretKey", "accountName", "connectionString",
    "credentials", "selector",
]
README_CODE_LANGUAGES = {"python", "go", "typescript", "javascript", "java", "rust"}


def read_yaml(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def schema_id(interface_type, suffix=""):
    return "rc-object-storage-" + interface_type.replace("_", "-") + suffix


def fields_of(interface_type):
    fields = {"access", "bucketName"}
    if interface_type == "s3_compatible":
        fields.add("pathStyle")
    if interface_type == "azure_blob":
        fields.add("accountName")
    return fields


def closed_lists_of(interface_type):
    return {"interface.access[]": ACCESS_VALUES}


@pytest.fixture(scope="module")
def release():
    return read_yaml(RELEASE)


def interface_schema(spec, interface_type):
    [schema] = [entry["schema"] for entry in spec["schemas"] if entry["id"] == schema_id(interface_type)]
    return schema["properties"]["interface"]


class TypeValidator:
    """Checks a Condition the way a profile validator does for one interface type.

    It applies every schema of the type, the closed value lists of the type, and the rule that a field
    declared for some interface types may only be used on those types.
    """

    def __init__(self, interface_type, spec):
        self.interface_type = interface_type
        self.validators = [
            Draft202012Validator(entry["schema"])
            for entry in spec["schemas"]
            if entry["appliesToInterfaceType"] == interface_type
        ]
        self.declared = {
            entry["name"] for entry in spec["interfaceFields"] if entry["targetType"] == interface_type
        }
        self.declared_anywhere = {entry["name"] for entry in spec["interfaceFields"]}
        self.closed = {
            entry["field"]: set(entry["values"])
            for entry in spec["fieldValues"]
            if entry["targetType"] == interface_type
        }

    def closed_values(self, interface):
        for field, allowed in self.closed.items():
            path = field.removeprefix("interface.")
            if path.endswith("[]"):
                name = path.removesuffix("[]")
                raw = interface.get(name)
                values = raw if isinstance(raw, list) else []
            else:
                values = [interface[path]] if path in interface else []
            for value in values:
                if value not in allowed:
                    yield f"{value!r} is not a value of {field} for {self.interface_type}"

    def errors(self, document):
        found = [error.message for validator in self.validators for error in validator.iter_errors(document)]
        interface = document.get("interface") if isinstance(document, dict) else None
        if isinstance(interface, dict):
            for field in interface:
                if field in self.declared_anywhere and field not in self.declared:
                    found.append(f"{field} is not a field of {self.interface_type}")
            found.extend(self.closed_values(interface))
        return found

    def validate(self, document):
        assert self.errors(document) == []

    def is_valid(self, document):
        return not self.errors(document)


@pytest.fixture(scope="module")
def validators(release):
    return {name: TypeValidator(name, release["spec"]) for name in ALL_TYPES}


def condition(interface_type, configuration=None, access=("read",), **fields):
    result = {"kind": KIND, "interface": {"type": interface_type, "access": list(access), **fields}}
    if configuration is not None:
        result["configuration"] = configuration
    return result


def env(*pairs):
    return [{"property": prop, "name": name} for prop, name in pairs]


def test_release_identity_and_semantic_schema(release):
    assert release["apiVersion"] == "runtimeconditions.io/v1alpha1"
    assert release["kind"] == "RuntimeConditionsExtensionDefinition"
    assert release["metadata"]["id"] == EXTENSION_ID
    assert release["metadata"]["version"] == "0.1.0"
    assert [kind["name"] for kind in release["spec"]["kinds"]] == [KIND]
    assert "dependencies" not in release["spec"]
    schema = read_yaml(SCHEMAS / "runtimeconditions.extension-semantic.schema.yaml")
    Draft202012Validator(schema).validate(release)


def test_every_node_has_a_description(release):
    sys.path.insert(0, str(REPO / "tooling/common"))
    try:
        from check_extension_pr import definition_problems, readme_problems
    finally:
        sys.path.pop(0)
    assert definition_problems(release) == []
    assert readme_problems(ROOT / "README.md") == []


def test_kind_namespacing():
    sys.path.insert(0, str(REPO / "tooling/common"))
    try:
        from check_kind_namespacing import check_extension
    finally:
        sys.path.pop(0)
    assert check_extension(RELEASE) == []


def test_every_interface_type_has_an_interface_and_a_configuration_schema(release):
    spec = release["spec"]
    assert [entry["name"] for entry in spec["interfaceTypes"]] == ALL_TYPES
    assert all(entry["targetKind"] == KIND and entry["description"] for entry in spec["interfaceTypes"])
    ids = {}
    for entry in spec["schemas"]:
        assert entry["appliesToKind"] == KIND
        assert entry["description"]
        Draft202012Validator.check_schema(entry["schema"])
        ids.setdefault(entry["appliesToInterfaceType"], []).append(entry["id"])
    assert set(ids) == set(ALL_TYPES)
    for interface_type, found in ids.items():
        assert sorted(found) == [schema_id(interface_type), schema_id(interface_type, "-configuration")]
    [field] = spec["conditionFields"]
    assert field["name"] == "configuration"
    assert field["appliesToKinds"] == [KIND]
    assert field["appliesToInterfaceTypes"] == ALL_TYPES


def test_interface_fields_match_the_schemas(release):
    spec = release["spec"]
    for entry in spec["interfaceFields"]:
        assert entry["targetKind"] == KIND
        assert entry["description"]
    for interface_type in ALL_TYPES:
        declared = {
            entry["name"]: entry["description"]
            for entry in spec["interfaceFields"]
            if entry["targetType"] == interface_type
        }
        assert set(declared) == fields_of(interface_type)
        interface = interface_schema(spec, interface_type)
        assert interface["required"] == ["type", "access"]
        assert interface["additionalProperties"] is True
        properties = interface["properties"]
        assert set(properties) == set(declared) | {"type"}
        assert properties["type"]["const"] == interface_type
        for name, description in declared.items():
            assert properties[name]["description"] == description


def test_closed_lists_match_the_schema_enums(release):
    spec = release["spec"]
    found = {}
    for entry in spec["fieldValues"]:
        assert entry["targetKind"] == KIND
        assert set(entry["valueDescriptions"]) == set(entry["values"])
        assert all(entry["valueDescriptions"].values())
        found.setdefault(entry["targetType"], {})[entry["field"]] = entry["values"]
    for interface_type in ALL_TYPES:
        expected = closed_lists_of(interface_type)
        assert found[interface_type] == expected
        properties = interface_schema(spec, interface_type)["properties"]
        for field, values in expected.items():
            assert field == "interface.access[]"
            assert properties["access"]["items"]["enum"] == values


@pytest.mark.parametrize("interface_type", ALL_TYPES)
def test_type_with_access_is_valid(validators, interface_type):
    check = validators[interface_type]
    check.validate(condition(interface_type, access=["read"]))
    check.validate(condition(interface_type, access=ACCESS_VALUES, bucketName="app-assets"))
    check.validate({**condition(interface_type), "name": "assets", "optional": True})


@pytest.mark.parametrize("interface_type", ALL_TYPES)
def test_access_validation(validators, interface_type):
    check = validators[interface_type]
    for action in ACCESS_VALUES:
        check.validate(condition(interface_type, access=[action]))
    for bad in ([], ["read", "read"], ["PutObject"], ["READ"], ["admin"], "read"):
        assert not check.is_valid(condition(interface_type, access=bad))
    without_access = {"kind": KIND, "interface": {"type": interface_type}}
    assert not check.is_valid(without_access)


def test_path_style_only_on_s3_compatible(validators):
    for value in (True, False):
        validators["s3_compatible"].validate(condition("s3_compatible", pathStyle=value))
    for bad in ("true", 1, None):
        assert not validators["s3_compatible"].is_valid(condition("s3_compatible", pathStyle=bad))
    for interface_type in ("gcs", "azure_blob", "any"):
        assert not validators[interface_type].is_valid(condition(interface_type, pathStyle=True))


def test_account_name_only_on_azure_blob(validators):
    validators["azure_blob"].validate(condition("azure_blob", accountName="mystorageacct"))
    for bad in ("", 123, None, True):
        assert not validators["azure_blob"].is_valid(condition("azure_blob", accountName=bad))
    for interface_type in ("s3_compatible", "gcs", "any"):
        assert not validators[interface_type].is_valid(condition(interface_type, accountName="mystorageacct"))


@pytest.mark.parametrize("interface_type", ALL_TYPES)
def test_bucket_name_validation(validators, interface_type):
    check = validators[interface_type]
    check.validate(condition(interface_type, bucketName="my-app-bucket"))
    for bad in ("", 123, None, True):
        assert not check.is_valid(condition(interface_type, bucketName=bad))


@pytest.mark.parametrize("interface_type", ALL_TYPES)
def test_schema_checks_its_own_type(validators, interface_type):
    other = "s3_compatible" if interface_type != "s3_compatible" else "gcs"
    assert not validators[interface_type].is_valid(condition(other))
    assert not validators[interface_type].is_valid({"kind": "rc.model", "interface": {"type": interface_type, "access": ["read"]}})


def test_fields_from_other_extensions_are_allowed(validators):
    validators["s3_compatible"].validate({**condition("s3_compatible", customField=1), "customTop": True})


@pytest.mark.parametrize("interface_type", ALL_TYPES)
def test_configuration_shape(release, interface_type):
    spec = release["spec"]
    [schema] = [
        entry["schema"]
        for entry in spec["schemas"]
        if entry["id"] == schema_id(interface_type, "-configuration")
    ]
    assert schema["properties"]["configuration"]["$ref"] == "#/$defs/configuration"
    definitions = schema["$defs"]
    plain, choices = definitions["configuration"]["oneOf"]
    assert plain["required"] == ["env"] and plain["additionalProperties"] is False
    assert choices["required"] == ["alternatives"] and choices["additionalProperties"] is False
    alternatives = choices["properties"]["alternatives"]
    assert alternatives["minItems"] == 2
    item = alternatives["items"]
    assert item["required"] == ["env"] and item["additionalProperties"] is False
    expected = {"env", "type"} if interface_type == "any" else {"env"}
    if interface_type == "any":
        assert item["properties"]["type"]["enum"] == CONCRETE_TYPES
    assert set(item["properties"]) == expected
    env_input = definitions["envInput"]
    assert env_input["required"] == ["property", "name"]
    assert env_input["additionalProperties"] is False
    assert set(env_input["properties"]) == {"property", "name", "sensitive", "required"}
    for prop in ENV_PROPERTIES:
        assert prop in env_input["properties"]["property"]["description"]
    env_list = definitions["envList"]
    assert env_list["minItems"] == 1 and env_list["uniqueItems"] is True


@pytest.mark.parametrize("interface_type", ALL_TYPES)
def test_configuration_accepts_any_setting(validators, interface_type):
    entries = [
        {
            "property": prop,
            "name": "STORAGE_" + prop.upper(),
            "sensitive": prop in ("accessKey", "secretKey", "credentials", "connectionString"),
            "required": True,
        }
        for prop in ENV_PROPERTIES + ["customSetting"]
    ]
    check = validators[interface_type]
    check.validate(condition(interface_type, {"env": entries}))
    check.validate(condition(interface_type, {"alternatives": [{"env": entries[:1]}, {"env": entries}]}))


@pytest.mark.parametrize("interface_type", ALL_TYPES)
@pytest.mark.parametrize(
    "configuration",
    [
        {},
        {"env": []},
        {"env": [{"property": "bucket"}]},
        {"env": [{"name": "OBJECT_STORAGE_BUCKET"}]},
        {"env": [{"property": "Bucket", "name": "OBJECT_STORAGE_BUCKET"}]},
        {"env": [{"property": "access_key", "name": "AWS_ACCESS_KEY_ID"}]},
        {"env": [{"property": "bucket", "name": ""}]},
        {"env": [{"property": "bucket", "name": "1BUCKET"}]},
        {"env": [{"property": "bucket", "name": "STORAGE BUCKET"}]},
        {"env": [{"property": "bucket", "name": "storage.bucket"}]},
        {"env": [{"property": "bucket", "name": "OBJECT_STORAGE_BUCKET", "value": "my-bucket"}]},
        {"env": [{"property": "secretKey", "name": "AWS_SECRET_ACCESS_KEY", "sensitive": "yes"}]},
        {"env": [{"property": "bucket", "name": "OBJECT_STORAGE_BUCKET", "required": "yes"}]},
        {"env": env(("bucket", "BUCKET"), ("bucket", "BUCKET"))},
        {"env": env(("bucket", "BUCKET")), "alternatives": []},
        {"alternatives": [{"env": env(("bucket", "BUCKET"))}]},
        {"alternatives": [{"env": env(("bucket", "A"))}, {"env": []}]},
        {"alternatives": [{"env": env(("bucket", "A"))}, {"provider": "aws"}]},
        {"bucket": "OBJECT_STORAGE_BUCKET"},
        ["OBJECT_STORAGE_BUCKET"],
        "OBJECT_STORAGE_BUCKET",
    ],
)
def test_configuration_rejects_bad_shapes(validators, interface_type, configuration):
    assert not validators[interface_type].is_valid(condition(interface_type, configuration))


def test_alternatives_of_any_name_their_backend(validators):
    check = validators["any"]
    for name in CONCRETE_TYPES:
        check.validate(condition("any", {"alternatives": [{"type": name, "env": env(("bucket", "A"))},
                                                          {"env": env(("bucket", "B"))}]}))
    selector = {"alternatives": [
        {"type": "s3_compatible", "env": env(("selector", "STORAGE_BACKEND"), ("bucket", "S3_BUCKET"))},
        {"type": "gcs", "env": env(("selector", "STORAGE_BACKEND"), ("bucket", "GCS_BUCKET"))},
        {"type": "azure_blob", "env": env(("selector", "STORAGE_BACKEND"), ("bucket", "AZURE_CONTAINER"))},
    ]}
    check.validate(condition("any", selector))
    for bad in ("any", "s3", "MinIO", "", 1):
        alternatives = {"alternatives": [{"type": bad, "env": env(("bucket", "A"))}, {"env": env(("bucket", "B"))}]}
        assert not check.is_valid(condition("any", alternatives))


@pytest.mark.parametrize("interface_type", CONCRETE_TYPES)
def test_only_alternatives_of_any_take_a_type(validators, interface_type):
    choices = {"alternatives": [{"type": interface_type, "env": env(("bucket", "A"))}, {"env": env(("bucket", "B"))}]}
    assert not validators[interface_type].is_valid(condition(interface_type, choices))


def code_profiles():
    path = ROOT / "tests/profiles.yaml"
    if not path.exists():
        return [pytest.param(None, id="profiles-yaml-missing")]
    return [pytest.param(entry, id=str(entry["id"])) for entry in read_yaml(path)]


@pytest.mark.parametrize("entry", code_profiles())
def test_profiles_written_from_code(validators, entry):
    assert entry is not None, "tests/profiles.yaml is missing"
    if entry.get("expect") == "fail":
        assert entry["reason"]
    else:
        assert entry["source"] and entry["code"]
    conditions = entry.get("conditions") or [entry["condition"]]
    results = []
    for item in conditions:
        check = validators.get(item.get("interface", {}).get("type"))
        results.append(check is not None and check.is_valid(item))
    if entry.get("expect") == "fail":
        assert not all(results)
    else:
        assert all(results)


def test_profiles_cover_every_type():
    entries = read_yaml(ROOT / "tests/profiles.yaml")
    ids = [entry["id"] for entry in entries]
    assert len(ids) == len(set(ids))
    passing = [entry for entry in entries if entry.get("expect") != "fail"]
    types = {
        item["interface"]["type"]
        for entry in passing
        for item in entry.get("conditions") or [entry["condition"]]
    }
    assert types == set(ALL_TYPES)
    assert any(entry.get("expect") == "fail" for entry in entries)


def description_examples(release):
    spec = release["spec"]
    texts = [entry["description"] for entry in spec["kinds"] + spec["interfaceTypes"]]
    return [
        yaml.safe_load(token.content)
        for text in texts
        for token in MarkdownIt().parse(text)
        if token.type == "fence" and token.info == "condition"
    ]


def test_description_examples_are_valid(release, validators):
    examples = description_examples(release)
    assert {example["interface"]["type"] for example in examples} == set(ALL_TYPES)
    for example in examples:
        assert example["kind"] == KIND
        validators[example["interface"]["type"]].validate(example)


def test_every_type_description_has_an_example(release):
    for entry in release["spec"]["interfaceTypes"]:
        fences = [token for token in MarkdownIt().parse(entry["description"]) if token.type == "fence"]
        assert 1 <= len(fences) <= 2, entry["name"]
        assert all(token.info == "condition" for token in fences)
        assert entry["description"].count("Example: ") == len(fences), entry["name"]


def example_files():
    return sorted((ROOT / "examples").glob("*.yaml"))


def test_examples_are_valid_profiles(release, validators):
    files = example_files()
    assert files
    for path in files:
        profile = read_yaml(path)
        assert profile["apiVersion"] == "runtimeconditions.io/v1alpha1"
        assert profile["kind"] == "RuntimeConditionsProfile"
        assert profile["extensions"] == [release["metadata"]["id"] + ":" + release["metadata"]["version"]]
        names = [item.get("name") for item in profile["conditions"]]
        if len(names) > 1:
            assert all(names) and len(set(names)) == len(names), path.name
        for item in profile["conditions"]:
            validators[item["interface"]["type"]].validate(item)


def test_multi_bucket_profile_uses_named_conditions(release, validators):
    profile = {
        "apiVersion": "runtimeconditions.io/v1alpha1",
        "kind": "RuntimeConditionsProfile",
        "metadata": {"name": "etl-copy"},
        "workload": {"uri": "https://example.com/etl-copy"},
        "extensions": [release["metadata"]["id"] + ":" + release["metadata"]["version"]],
        "conditions": [
            {
                "name": "input-bucket",
                "kind": KIND,
                "interface": {"type": "s3_compatible", "access": ["read"]},
                "configuration": {"env": [{"property": "bucket", "name": "INPUT_BUCKET", "required": True}]},
            },
            {
                "name": "output-bucket",
                "kind": KIND,
                "interface": {"type": "s3_compatible", "access": ["write"]},
                "configuration": {"env": [{"property": "bucket", "name": "OUTPUT_BUCKET", "required": True}]},
            },
        ],
    }
    names = [item.get("name") for item in profile["conditions"]]
    assert all(names) and len(set(names)) == len(names)
    for item in profile["conditions"]:
        validators[item["interface"]["type"]].validate(item)


def test_readme_examples_pair_code_with_its_profile(validators):
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "aws.s3" in text
    tokens = MarkdownIt().parse(text)
    blocks = [token for token in tokens if token.type in ("fence", "code_block")]
    assert len(blocks) >= 2 and len(blocks) % 2 == 0
    examples = {path.name: read_yaml(path) for path in example_files()}
    shown = []
    for code, output in zip(blocks[::2], blocks[1::2]):
        assert code.info in README_CODE_LANGUAGES
        assert output.info == "yaml"
        profile = yaml.safe_load(output.content)
        matches = [name for name, example in examples.items() if example == profile]
        assert matches, "a README profile is not one of the files in examples/"
        shown.extend(matches)
        for item in profile["conditions"]:
            validators[item["interface"]["type"]].validate(item)
    assert sorted(shown) == sorted(examples)

