import module_catalog


def test_the_list_has_the_built_in_modules():
    names = module_catalog.names()
    assert "Task Tracker" in names and "Work Order V2" in names


def test_match_finds_the_module_a_report_names():
    assert module_catalog.match("Our inspection is blank") == "Inspections"
    assert module_catalog.match("The Work Order V2 list is empty") == "Work Order V2"
    assert module_catalog.match("nothing to see here") is None
