from api.crypto_networks import (
    CRYPTO_NETWORK_BY_VALUE,
    CRYPTO_NETWORK_CHOICES,
    CRYPTO_NETWORKS,
)


def test_network_values_are_unique_and_fit_one_choice_list() -> None:
    values = [network.value for network in CRYPTO_NETWORKS]
    assert len(values) == len(set(values))
    # Discord allows at most 25 choices per option.
    assert len(CRYPTO_NETWORK_CHOICES) <= 25


def test_nano_is_a_selectable_network() -> None:
    network = CRYPTO_NETWORK_BY_VALUE["xno"]
    assert network.name == "Nano"
    assert ("Nano", "xno") in [(choice.name, choice.value) for choice in CRYPTO_NETWORK_CHOICES]
