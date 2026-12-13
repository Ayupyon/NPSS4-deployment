"""Build representative standalone 59.4 item bundle fixtures."""

import contextlib
import hashlib
import json
import pathlib
import sqlite3
import zipfile

SCHEMA = pathlib.Path(__file__).parent / "fixtures/item-schema.sql"
ICON = "assets/image/item/custom.png"


def encoded(value: object) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()


def create_database(path: pathlib.Path) -> None:
    with contextlib.closing(sqlite3.connect(path)) as database, database:
        database.executescript(SCHEMA.read_text())
        database.executemany(
            "INSERT INTO kg_item_m (item_id,item_tab_id,item_category_id,name,merchandise_flag) VALUES (?,1,?,?,0)",
            [(identity, identity, f"Currency {identity}") for identity in (2, 3, 4)],
        )
        database.execute(
            "INSERT INTO recovery_item_m (recovery_item_id,name,recovery_type,recovery_value,description,small_asset) VALUES (1,'Sugar',1,100,'Restore LP',?)",
            (ICON,),
        )


def metadata(path: pathlib.Path) -> dict:
    documents = {"general": {}, "recovery": {}}
    with contextlib.closing(sqlite3.connect(path)) as database:
        database.row_factory = sqlite3.Row
        for kind, table, key in (
            ("general", "kg_item_m", "item_id"),
            ("recovery", "recovery_item_m", "recovery_item_id"),
        ):
            for row in database.execute(f'SELECT * FROM "{table}"'):
                documents[kind][str(row[key])] = {
                    "origin": "official" if row[key] < 1000001 else "custom",
                    "archived": False,
                    "item": dict(row),
                    "asset_overrides": {},
                }
    return {
        "schema_version": 1,
        "base_client_version": "59.4",
        "revision": "fixture",
        "built_at": "fixed",
        "documents": documents,
    }


def seal_database(directory: pathlib.Path) -> pathlib.Path:
    content = (directory / "item.db_").read_bytes()
    package = directory / "client/update" / f"item_db_{hashlib.sha256(content).hexdigest()[:8]}.zip"
    package.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr(zipfile.ZipInfo("db/item/item.db_"), content)
    return package


def create_bundle(directory: pathlib.Path) -> pathlib.Path:
    directory.mkdir(parents=True, exist_ok=True)
    create_database(directory / "item.db_")
    (directory / "catalog_meta.json").write_bytes(encoded(metadata(directory / "item.db_")))
    (directory / "assets_manifest.json").write_bytes(encoded({"assets": {}}))
    return seal_database(directory)


def install_asset(directory: pathlib.Path, content: bytes, virtual: str = ICON) -> tuple[pathlib.Path, str]:
    digest = hashlib.sha256(content).hexdigest()
    filename = f"assets/{digest}.png"
    path = directory / filename
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(content)
    record = {"path": filename, "size": len(content), "sha256": digest, "md5": hashlib.md5(content).hexdigest()}
    assets = {virtual: record}
    metadata_path = directory / "catalog_meta.json"
    value = json.loads(metadata_path.read_bytes())
    value["documents"]["recovery"]["1"]["asset_overrides"] = {virtual: path.name}
    metadata_path.write_bytes(encoded(value))
    (directory / "assets_manifest.json").write_bytes(encoded({"assets": assets}))
    package = directory / "client/update" / f"item_assets_{hashlib.sha256(encoded(assets)).hexdigest()[:8]}.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr(zipfile.ZipInfo(virtual), content)
    return package, filename


STRUCTURAL_FAILURES = (
    "two-table skeleton",
    "missing auxiliary table",
    "missing table columns",
    "empty catalogs",
    "empty recovery",
    "missing currency 2",
    "missing currency 3",
    "missing currency 4",
    "wrong currency category",
    "archived currency",
    "custom currency",
    "metadata count mismatch",
    "metadata identity mismatch",
    "metadata row mismatch",
    "missing assets manifest",
    "invalid assets manifest",
)
ASSET_FAILURES = (
    "missing asset ZIP",
    "corrupt asset ZIP",
    "missing asset member",
    "wrong asset payload",
    "extra asset member",
    "missing asset blob",
    "wrong asset blob",
    "wrong asset size",
    "wrong asset md5",
    "bad manifest record",
    "undeclared override",
    "missing declared override",
)


def break_structure(directory: pathlib.Path, failure: str) -> None:
    path = directory / "item.db_"
    value = json.loads((directory / "catalog_meta.json").read_bytes())
    with contextlib.closing(sqlite3.connect(path)) as database, database:
        if failure == "two-table skeleton":
            names = [row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for name in names:
                if name not in ("kg_item_m", "recovery_item_m"):
                    database.execute(f'DROP TABLE "{name}"')
        elif failure == "missing auxiliary table":
            database.execute("DROP TABLE award_m")
        elif failure == "missing table columns":
            database.executescript("DROP TABLE award_m; CREATE TABLE award_m (award_id INTEGER);")
        elif failure == "empty catalogs":
            database.executescript("DELETE FROM kg_item_m; DELETE FROM recovery_item_m;")
        elif failure == "empty recovery":
            database.execute("DELETE FROM recovery_item_m")
        elif failure.startswith("missing currency"):
            database.execute("DELETE FROM kg_item_m WHERE item_id=?", (int(failure[-1]),))
        elif failure == "wrong currency category":
            database.execute("UPDATE kg_item_m SET item_category_id=99 WHERE item_id=2")
    if failure in STRUCTURAL_FAILURES[:9]:
        value = metadata(path)
    elif failure == "archived currency":
        value["documents"]["general"]["2"]["archived"] = True
    elif failure == "custom currency":
        value["documents"]["general"]["2"]["origin"] = "custom"
    elif failure == "metadata count mismatch":
        del value["documents"]["general"]["2"]
    elif failure == "metadata identity mismatch":
        value["documents"]["general"]["999"] = value["documents"]["general"].pop("2")
    elif failure == "metadata row mismatch":
        value["documents"]["general"]["2"]["item"]["item_id"] = 999
    (directory / "catalog_meta.json").write_bytes(encoded(value))
    seal_database(directory)
    if failure == "missing assets manifest":
        (directory / "assets_manifest.json").unlink()
    elif failure == "invalid assets manifest":
        (directory / "assets_manifest.json").write_text('{"assets": []}')


def break_assets(directory: pathlib.Path, failure: str, content: bytes) -> None:
    package, filename = install_asset(directory, content)
    manifest_path = directory / "assets_manifest.json"
    assets = json.loads(manifest_path.read_bytes())["assets"]
    if failure == "missing asset ZIP":
        package.unlink()
    elif failure == "corrupt asset ZIP":
        package.write_bytes(b"not ZIP")
    elif failure in ("missing asset member", "wrong asset payload", "extra asset member"):
        with zipfile.ZipFile(package, "w") as archive:
            if failure != "missing asset member":
                archive.writestr(ICON, b"x" * len(content) if failure == "wrong asset payload" else content)
            if failure == "extra asset member":
                archive.writestr("assets/image/item/unexpected.png", content)
    elif failure == "missing asset blob":
        (directory / filename).unlink()
    elif failure == "wrong asset blob":
        (directory / filename).write_bytes(b"x" * len(content))
    elif failure in ("wrong asset size", "wrong asset md5", "bad manifest record"):
        record = assets[ICON]
        if failure == "wrong asset size":
            record["size"] += 1
        elif failure == "wrong asset md5":
            record["md5"] = "f" * 32
        else:
            record["size"] = "invalid"
        manifest_path.write_bytes(encoded({"assets": assets}))
        target = package.with_name(f"item_assets_{hashlib.sha256(encoded(assets)).hexdigest()[:8]}.zip")
        package.replace(target)
    elif failure == "undeclared override":
        path = directory / "catalog_meta.json"
        value = json.loads(path.read_bytes())
        value["documents"]["recovery"]["1"]["asset_overrides"] = {}
        path.write_bytes(encoded(value))
    elif failure == "missing declared override":
        manifest_path.write_text('{"assets": {}}')
