from contexts.payment_rail.domain import ach_config, ach_directory as d
from contexts.payment_rail.domain.ach_validation import routing_number_issues


def test_every_directory_number_passes_the_checksum():
    for number in d.LEAFY_DIRECTORY:
        assert routing_number_issues(number) == [], number


def test_the_stale_set_is_in_leafys_directory_and_not_in_fedachs():
    assert d.STALE_ROUTING_NUMBERS
    for number in d.STALE_ROUTING_NUMBERS:
        assert d.in_leafy_directory(number) and not d.in_fedach_directory(number)


def test_fedachs_directory_is_a_subset_of_leafys():
    assert set(d.FEDACH_DIRECTORY) < set(d.LEAFY_DIRECTORY)


def test_the_odfi_id_is_the_routing_number_without_its_check_digit():
    cfg = ach_config.DEFAULT_CONFIG
    assert cfg.odfi_routing_number[:8] == cfg.odfi_id
    assert d.in_fedach_directory(cfg.odfi_routing_number)


def test_the_exposure_limit_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("ACH_EXPOSURE_LIMIT_CENTS", "12345")
    assert ach_config.AchConfig.from_env().exposure_limit_cents == 12345
    monkeypatch.delenv("ACH_EXPOSURE_LIMIT_CENTS")
    assert ach_config.AchConfig.from_env().exposure_limit_cents == 500_000_000
