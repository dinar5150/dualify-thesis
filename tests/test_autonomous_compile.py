from scripts.research.autonomous_compile import extract_from_body


def test_prefix_projection_is_derived_from_literal_not_function_name():
    source = 'def f(items):\n    return [s[:s.index("|")] for s in items]\n'
    result = extract_from_body(source, {"items": "List[str]"}, "List[str]")
    assert result is not None
    assert result["scope"] == "exact"
    assert "Contains" in result["domain_constraints"][0]
    assert "'|'" in result["postcondition"]


def test_unknown_helper_and_overlapping_delimiter_abstain():
    assert extract_from_body(
        'def f(items):\n    return [s[:s.index("aa")] for s in items]\n',
        {"items": "List[str]"}, "List[str]",
    ) is None
    assert extract_from_body(
        "def f(items):\n    return zip_exact(items[:-1], items[1:])\n",
        {"items": "List[T]"}, "List[Tuple[T, T]]",
    ) is None


def test_mean_range_is_explicitly_partial():
    result = extract_from_body(
        "def f(v):\n    return sum(v) / len(v)\n", {"v": "List[float]"}, "float",
    )
    assert result is not None
    assert result["scope"] == "real_mean_range"
    assert result["domain_constraints"] == ["Length(v) > 0"]


def test_legacy_canonicalizer_delimiter_interference_causes_abstention():
    assert extract_from_body(
        'def f(items):\n    return [s[:s.index(";")] for s in items]\n',
        {"items": "List[str]"}, "List[str]",
    ) is None
