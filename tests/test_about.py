"""Reading a version's About.xml."""

import time

import pytest

from rimworld_logs_db import about

FULL = b"""\xef\xbb\xbf<?xml version="1.0" encoding="utf-8"?>
<ModMetaData>
  <modDependencies>
    <li><packageId>brrainz.harmony</packageId><displayName>Harmony</displayName></li>
  </modDependencies>
  <name>Some Mod</name>
  <PackageId>Someone.SomeMod</PackageId>
  <author>Someone</author>
  <supportedVersions><li>1.6</li><li>1.7</li></supportedVersions>
  <modDependenciesByVersion>
    <v1.7><li><packageId>Ludeon.RimWorld.Odyssey</packageId></li><li><packageId>brrainz.Harmony</packageId></li></v1.7>
  </modDependenciesByVersion>
  <loadAfter><li>Ludeon.RimWorld</li></loadAfter>
  <loadAfterByVersion><v1.7><li>Other.Mod</li></v1.7></loadAfterByVersion>
  <url>https://github.com/someone/somemod</url>
</ModMetaData>
"""


def test_reads_the_fields_and_keeps_other_mods_ids_out_of_its_own():
    a = about.parse(FULL)
    assert a["about_parse"] == "ok"
    assert a["package_id"] == "someone.somemod" and a["package_id_raw"] == "Someone.SomeMod"
    assert a["name"] == "Some Mod" and a["author"] == "Someone"
    assert a["supported_versions"] == ["1.6", "1.7"]
    assert a["dependencies"] == ["brrainz.harmony", "ludeon.rimworld.odyssey"]
    assert a["dependencies_by_version"] == {"1.7": ["ludeon.rimworld.odyssey", "brrainz.harmony"],
                                            "1.6": ["brrainz.harmony"]}
    assert a["load_after"] == ["ludeon.rimworld", "other.mod"]
    assert a["url"] == "https://github.com/someone/somemod"


def requirements(by_version, versions="1.3 1.6 1.7", plain="new.lib", broken=False):
    """dependencies_by_version of a file with these lists: {tag: packageIds, or None for <tag/>}."""
    def li(ids):
        return "".join(f"<li><packageId>{i}</packageId></li>" for i in ids.split())
    lists = "".join(f"<{t}/>" if ids is None else f"<{t}>{li(ids)}</{t}>" for t, ids in by_version)
    a = about.parse((f"<ModMetaData>{'&' if broken else ''}<packageId>a.b</packageId>"
                     f"<supportedVersions>{''.join(f'<li>{v}</li>' for v in versions.split())}</supportedVersions>"
                     f"<modDependencies>{li(plain)}</modDependencies>"
                     + (f"<modDependenciesByVersion>{lists}</modDependenciesByVersion>" if by_version else "")
                     + "</ModMetaData>").encode())
    assert a["about_parse"] == ("fallback" if broken else "ok")
    return a["dependencies_by_version"]


@pytest.mark.parametrize("broken", [False, True])
def test_a_versions_own_requirements_take_the_place_of_the_plain_ones(broken):
    def by(lists, **k):
        return requirements(lists, broken=broken, **k)
    # A RimWorld of Magic's case: the old library is asked for on 1.3 alone.
    assert by([("v1.3", "Old.Lib new.lib")]) == {"1.7": ["new.lib"], "1.6": ["new.lib"], "1.3": ["old.lib", "new.lib"]}
    assert by([("v1.7", None), ("V1.6", "")]) == {"1.7": [], "1.6": [], "1.3": ["new.lib"]}      # empty: needs nothing
    assert by([("V1.7", "x.y"), ("v1.7", "late.one")], versions="1.7") == {"1.7": ["x.y"]}     # the first of two
    assert by([("v1.8", "x.y")], versions="1.7.5041") == {"1.8": ["x.y"], "1.7": ["new.lib"]}  # not supported yet
    assert list(by([("v1.9", "x.y")], versions="1.10 1.9")) == ["1.10", "1.9"]                # 1.10 is the newer
    assert by([]) == {}


def test_requirements_by_version_stay_small_whatever_the_file_says():
    many = " ".join(f"lib.n{i}" for i in range(1500))
    versions = " ".join(f"1.{i}" for i in range(3000))
    start = time.time()
    a = requirements([("v1.1", "x.y")], versions=versions, plain=many)
    assert list(a) == ["1.2999"] and len(a["1.2999"]) == 1500  # the newest is always there
    assert len(requirements([("v1.1", "x.y")], versions=versions, plain="")) == about.MAX_BY_VERSION
    requirements([(f"v1.{i}", "x.y") for i in range(9000)], broken=True)
    assert time.time() - start < 2


def test_authors_list_is_joined():
    a = about.parse(b"<ModMetaData><packageId>a.b</packageId><authors><li>X</li><li>Y</li></authors></ModMetaData>")
    assert a["author"] == "X, Y"


def test_a_file_xml_refuses_falls_back_to_patterns():
    text = b"""<ModMetaData>
  <modDependencies><li><packageId>brrainz.harmony</packageId></li></modDependencies>
  <name>Salt & Pepper</name>
  <packageId>Cook.SaltPepper</packageId>
  <description>Tea & biscuits</description>
  <supportedVersions><li>1.6</li></supportedVersions>
</ModMetaData>"""
    a = about.parse(text)
    assert a["about_parse"] == "fallback"
    assert a["package_id"] == "cook.saltpepper" and a["name"] == "Salt & Pepper"
    assert a["dependencies"] == ["brrainz.harmony"] and a["supported_versions"] == ["1.6"]


def test_missing_and_oversized():
    assert about.parse(None)["about_parse"] == "missing"
    assert about.parse(b" " * (about.MAX_BYTES + 1))["about_parse"] == "too large"


def test_links_come_from_the_description_and_url_even_when_xml_refuses_the_file():
    good = (b"<ModMetaData><packageId>A.B</packageId><url>https://github.com/owner/mod/issues</url>"
            b"<description>Wiki: https://owner.github.io/Mod/wiki.html</description></ModMetaData>")
    assert about.parse(good)["links"] == {"source": ["https://github.com/owner/mod"],
                                          "channel": ["https://owner.github.io/Mod/"]}
    bad = good.replace(b"Wiki:", b"Wiki & more:")
    parsed = about.parse(bad)
    assert parsed["about_parse"] == "fallback" and parsed["links"] == about.parse(good)["links"]
    assert about.parse(None)["links"] == {"source": [], "channel": []}
