"""An executable build target, read from its name and written back as the asset's file name."""

from __future__ import annotations

import pytest

from bmk.domain.enums import ExeArch, ExeOS, LinuxBase
from bmk.domain.exe_target import ExeTarget, ExeTargetError, asset_name

# "2_34" with Arabic-Indic digits: str.isdigit() accepts them, a manylinux tag never holds them.
_ARABIC_INDIC_PIN = "manylinux_" + chr(0x662) + "_" + chr(0x663) + chr(0x664)


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("windows-x86_64", ExeTarget(ExeOS.WINDOWS, ExeArch.X86_64)),
        ("windows-aarch64", ExeTarget(ExeOS.WINDOWS, ExeArch.AARCH64)),
        ("linux-x86_64-manylinux", ExeTarget(ExeOS.LINUX, ExeArch.X86_64, LinuxBase.MANYLINUX)),
        ("linux-x86_64-manylinux_2_34", ExeTarget(ExeOS.LINUX, ExeArch.X86_64, LinuxBase.MANYLINUX, "2_34")),
        ("linux-x86_64-debian", ExeTarget(ExeOS.LINUX, ExeArch.X86_64, LinuxBase.DEBIAN)),
        ("linux-aarch64-debian-bookworm", ExeTarget(ExeOS.LINUX, ExeArch.AARCH64, LinuxBase.DEBIAN, "bookworm")),
    ],
)
def test_a_target_name_parses_and_writes_back_unchanged(name: str, expected: ExeTarget) -> None:
    target = ExeTarget.parse(name)

    assert target == expected
    assert target.name == name


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("", "not of the form"),
        ("linux", "not of the form"),
        ("macos-x86_64", "unknown os"),
        ("linux-i686-debian", "unknown arch"),
        ("Linux-x86_64-debian", "unknown os"),
        ("linux-x86_64", "needs a base"),
        ("windows-x86_64-debian", "takes no base"),
        ("linux-x86_64-alpine", "unknown base"),
        ("linux-x86_64-manylinux_2", "unknown base"),
        ("linux-x86_64-manylinux_2_", "unknown base"),
        ("linux-x86_64-" + _ARABIC_INDIC_PIN, "unknown base"),
        ("linux-x86_64-debian-", "unknown base"),
        ("linux-x86_64-debian-Bookworm", "unknown base"),
        ("linux-x86_64-debian-book worm", "unknown base"),
        (" linux-x86_64-debian", "unknown os"),
        ("linux-x86_64-debian\n", "unknown base"),
    ],
)
def test_a_malformed_name_is_refused_with_its_reason(name: str, reason: str) -> None:
    with pytest.raises(ExeTargetError) as caught:
        ExeTarget.parse(name)

    message = str(caught.value)
    assert reason in message
    assert repr(name) in message


@pytest.mark.os_agnostic
def test_a_refusal_is_a_value_error_so_a_boundary_validator_reports_it() -> None:
    assert issubclass(ExeTargetError, ValueError)


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("target", "glibc", "dirty", "expected"),
    [
        ("windows-x86_64", None, False, "mytool-1.2.3-windows-x86_64.exe"),
        ("linux-x86_64-manylinux", "2.28", False, "mytool-1.2.3-linux-x86_64-glibc2.28"),
        ("linux-x86_64-debian", "2.41", False, "mytool-1.2.3-linux-x86_64-glibc2.41"),
        ("linux-aarch64-debian-bookworm", "2.36", True, "mytool-1.2.3+dirty-linux-aarch64-glibc2.36"),
        ("windows-x86_64", None, True, "mytool-1.2.3+dirty-windows-x86_64.exe"),
    ],
)
def test_the_asset_name_carries_version_target_and_glibc(
    target: str, glibc: str | None, dirty: bool, expected: str
) -> None:
    assert asset_name("mytool", "1.2.3", ExeTarget.parse(target), glibc=glibc, dirty=dirty) == expected


@pytest.mark.os_agnostic
def test_two_linux_targets_on_one_glibc_get_one_asset_name() -> None:
    """Assets are named by glibc, so two bases resolving to the same glibc collide: the caller must see it."""
    manylinux = asset_name("t", "1", ExeTarget.parse("linux-x86_64-manylinux_2_28"), glibc="2.28", dirty=False)
    plain = asset_name("t", "1", ExeTarget.parse("linux-x86_64-manylinux"), glibc="2.28", dirty=False)

    assert manylinux == plain


@pytest.mark.os_agnostic
@pytest.mark.parametrize("glibc", [None, "", "2", "2.x", "2.28 ", "musl"])
def test_a_linux_asset_without_a_readable_glibc_is_refused(glibc: str | None) -> None:
    with pytest.raises(ExeTargetError, match="glibc"):
        asset_name("t", "1", ExeTarget.parse("linux-x86_64-debian"), glibc=glibc, dirty=False)


@pytest.mark.os_agnostic
def test_a_windows_asset_refuses_a_glibc() -> None:
    with pytest.raises(ExeTargetError, match="glibc"):
        asset_name("t", "1", ExeTarget.parse("windows-x86_64"), glibc="2.28", dirty=False)


@pytest.mark.os_agnostic
def test_the_longest_entry_and_version_fit_the_longest_target_part() -> None:
    """64 + 105 + 31: "-", "+dirty" and "-linux-aarch64-glibc2.NN" are the most a name adds."""
    version = "1." + "0." * 51 + "1"

    name = asset_name("e" * 64, version, ExeTarget.parse("linux-aarch64-debian"), glibc="2.99", dirty=True)

    assert len(name) == 200


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("entry", "version"),
    [("my/tool", "1"), ("t", "1/../../evil"), ("t", "1\\x"), ("..", "1"), ("t", ""), ("t", "1 2"), ("a" * 190, "1")],
    ids=["slash-in-entry", "slash-in-version", "backslash", "dot-entry", "empty-version", "space", "too-long"],
)
def test_an_asset_name_that_is_not_a_plain_file_name_is_refused(entry: str, version: str) -> None:
    """The name becomes a path under the output directory: nothing in it may leave that directory."""
    with pytest.raises(ExeTargetError, match="not a plain file name"):
        asset_name(entry, version, ExeTarget.parse("windows-x86_64"), glibc=None, dirty=False)
