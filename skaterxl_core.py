"""Read-only Unity asset index, cross-container resolver, and static mesh export.

Skater XL is one supported example, not a required game directory. The game files
are never modified. Offline mock tests do not guarantee compatibility with all Unity games.
"""
from __future__ import annotations

import os
import ntpath
import hashlib
import sqlite3
import subprocess
import tempfile
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import trimesh
from trimesh.visual.texture import TextureVisuals
from trimesh.visual.material import PBRMaterial

MODEL_TYPES = ("Mesh", "GameObject", "SkinnedMeshRenderer", "MeshFilter", "MeshRenderer")
IMAGE_TYPES = ("Texture2D", "Sprite")
SUFFIXES = {".bundle", ".unity3d", ".assets", ".asset", ".unity"}
LIMIT = 1500


def unity_name(name) -> str:
    return ntpath.basename(str(name or "").replace("/", "\\")).lower()


def game_data_path(folder: str | Path) -> Path:
    """Find a Unity game's *_Data directory without assuming a specific game.

    The user can select either the installation root, its *_Data folder, or a
    directory nested inside *_Data. With no unambiguous Unity data directory,
    retain the selected root (for nonstandard Unity layouts).
    """
    root = Path(folder).expanduser().resolve()
    # An explicit *_Data selection (or a folder inside one) takes priority.
    for candidate in (root, *root.parents):
        if candidate.is_dir() and candidate.name.lower().endswith("_data"):
            return candidate
    if not root.is_dir():
        return root
    # Prefer the game's own *_Data folder over unrelated tools/launchers.
    expected = f"{root.name}_data".lower()
    matching = [d for d in root.iterdir() if d.is_dir() and d.name.lower() == expected]
    if len(matching) == 1:
        return matching[0]
    candidates = [d for d in root.iterdir() if d.is_dir() and d.name.lower().endswith("_data")]
    return candidates[0] if len(candidates) == 1 else root


def is_container(path: Path) -> bool:
    name = path.name.lower()
    return (
        path.suffix.lower() in SUFFIXES
        or name in {"globalgamemanagers", "unity default resources", "unity_builtin_extra"}
        or (name.startswith("level") and name[5:].isdigit())
    )


def find_containers(root: Path) -> list[Path]:
    matches = []
    for base, dirs, filenames in os.walk(root):
        # Prevent accidentally scanning giant loose mod caches or backups.
        dirs[:] = [x for x in dirs if x.lower() not in {"__pycache__", ".git"}]
        for filename in filenames:
            p = Path(base) / filename
            if is_container(p):
                matches.append(p)
    return sorted(matches, key=lambda p: str(p).lower())


def default_cache_path(root: Path) -> Path:
    key = hashlib.sha256(os.path.normcase(str(root)).encode("utf-8")).hexdigest()[:18]
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".cache"))) / "SkaterXLAssetBrowser"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"index_{key}.sqlite3"


def connect_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=20000")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS bundles (
            path TEXT PRIMARY KEY, file_size INTEGER NOT NULL, modified_ns INTEGER NOT NULL,
            scan_id INTEGER NOT NULL, error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS cabs (
            cab TEXT NOT NULL, bundle TEXT NOT NULL,
            PRIMARY KEY(cab, bundle)
        );
        CREATE INDEX IF NOT EXISTS cabs_by_bundle ON cabs(bundle);
        CREATE TABLE IF NOT EXISTS assets (
            bundle TEXT NOT NULL, cab TEXT NOT NULL, path_id INTEGER NOT NULL,
            type TEXT NOT NULL, name TEXT NOT NULL,
            PRIMARY KEY(bundle, cab, path_id)
        );
        CREATE INDEX IF NOT EXISTS assets_by_type ON assets(type);
        CREATE INDEX IF NOT EXISTS assets_by_bundle ON assets(bundle);
        CREATE INDEX IF NOT EXISTS assets_by_name ON assets(name COLLATE NOCASE);
    """)
    return conn


@dataclass(frozen=True)
class AssetKey:
    bundle: str
    cab: str
    path_id: int
    type: str
    name: str


class MissingAsset(RuntimeError):
    """A referenced Unity serialized file or PathID is missing from the index."""


class Indexer:
    """Scan each Unity container one at a time, caching metadata in SQLite."""

    def __init__(self, root: Path, db_path: Path):
        self.root, self.db_path = root, db_path

    def scan(
        self, progress: Optional[Callable[[int, int, int, int, str], None]] = None,
        cancel: Optional[threading.Event] = None,
    ) -> tuple[int, int, int]:
        import UnityPy

        files = find_containers(self.root)
        completed = 0
        errors = 0
        new_files = 0
        scan_id = int(__import__("time").time_ns())
        conn = connect_db(self.db_path)
        try:
            for path in files:
                if cancel and cancel.is_set():
                    break
                bundle_path = str(path)
                try:
                    stat = path.stat()
                    prev = conn.execute(
                        "SELECT file_size,modified_ns,error FROM bundles WHERE path=?", (bundle_path,)
                    ).fetchone()
                    if prev and prev[0] == stat.st_size and prev[1] == stat.st_mtime_ns and not prev[2]:
                        conn.execute("UPDATE bundles SET scan_id=? WHERE path=?", (scan_id, bundle_path))
                    else:
                        env = UnityPy.load(bundle_path)
                        rows = []
                        cab_rows = []
                        for assets_file in env.assets:
                            cab = unity_name(getattr(assets_file, "name", path.name))
                            cab_rows.append((cab, bundle_path))
                            for obj in assets_file.objects.values():
                                typ = obj.type.name
                                try:
                                    name = str(obj.peek_name()) if typ in (
                                        "Mesh", "GameObject", "Material", "Texture2D", "Sprite",
                                        "TextAsset", "AudioClip", "Shader", "AnimationClip", "MonoBehaviour",
                                        "AnimatorController", "Font", "Avatar", "Cubemap",
                                    ) else ""
                                except Exception:
                                    name = ""
                                name = name.strip() or f"<{typ} #{int(obj.path_id)}>"
                                rows.append((bundle_path, cab, int(obj.path_id), typ, name))
                        # Replace only after a bundle was decoded successfully.
                        with conn:
                            conn.execute("DELETE FROM assets WHERE bundle=?", (bundle_path,))
                            conn.execute("DELETE FROM cabs WHERE bundle=?", (bundle_path,))
                            conn.executemany("INSERT INTO assets VALUES (?,?,?,?,?)", rows)
                            conn.executemany("INSERT OR IGNORE INTO cabs VALUES (?,?)", cab_rows)
                            conn.execute(
                                "INSERT OR REPLACE INTO bundles VALUES (?,?,?,?,?)",
                                (bundle_path, stat.st_size, stat.st_mtime_ns, scan_id, ""),
                            )
                        new_files += 1
                        del env
                except Exception as exc:
                    errors += 1
                    error_text = f"{type(exc).__name__}: {exc}"
                    try:
                        stat = path.stat()
                        with conn:
                            conn.execute("DELETE FROM assets WHERE bundle=?", (bundle_path,))
                            conn.execute("DELETE FROM cabs WHERE bundle=?", (bundle_path,))
                            conn.execute(
                                "INSERT OR REPLACE INTO bundles VALUES (?,?,?,?,?)",
                                (bundle_path, stat.st_size, stat.st_mtime_ns, scan_id, error_text[:600]),
                            )
                    except OSError:
                        pass
                completed += 1
                if progress and (completed % 10 == 0 or completed == len(files)):
                    progress(completed, len(files), new_files, errors, path.name)
            # Prune only after a FULL scan (cancellation must keep the prior cache).
            if not (cancel and cancel.is_set()):
                with conn:
                    conn.execute("DELETE FROM assets WHERE bundle IN (SELECT path FROM bundles WHERE scan_id!=?)", (scan_id,))
                    conn.execute("DELETE FROM cabs WHERE bundle IN (SELECT path FROM bundles WHERE scan_id!=?)", (scan_id,))
                    conn.execute("DELETE FROM bundles WHERE scan_id!=?", (scan_id,))
            return completed, new_files, errors
        finally:
            conn.close()


def query_assets(db_path: Path, search: str = "", typ: str = "All", limit: int = LIMIT):
    if not db_path.is_file():
        return [], 0
    conn = connect_db(db_path)
    try:
        where, params = [], []
        if typ != "All":
            if typ == "3D candidates":
                where.append("type IN (?,?,?,?,?)")
                params.extend(MODEL_TYPES)
            else:
                where.append("type=?")
                params.append(typ)
        if search.strip():
            # The raw percent/underscore wildcards are escaped to make searches literal.
            term = search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("(name LIKE ? ESCAPE '\\' OR bundle LIKE ? ESCAPE '\\' OR cab LIKE ? ESCAPE '\\')")
            params.extend([f"%{term}%"] * 3)
        clause = "WHERE " + " AND ".join(where) if where else ""
        count = conn.execute(f"SELECT COUNT(*) FROM assets {clause}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT bundle,cab,path_id,type,name FROM assets {clause} "
            "ORDER BY name COLLATE NOCASE, type LIMIT ?", [*params, int(limit)]
        ).fetchall()
        return [AssetKey(**dict(r)) for r in rows], count
    finally:
        conn.close()


def meshes_in_file(db_path: Path, key: AssetKey) -> list[AssetKey]:
    """Other meshes in this exact serialized file. No relationship is implied."""
    if not db_path.is_file():
        return []
    conn = connect_db(db_path)
    try:
        rows = conn.execute(
            "SELECT bundle,cab,path_id,type,name FROM assets "
            "WHERE bundle=? AND cab=? AND type='Mesh' ORDER BY name COLLATE NOCASE, path_id",
            (key.bundle, key.cab),
        )
        return [AssetKey(**dict(row)) for row in rows]
    finally:
        conn.close()


def known_types(db_path: Path) -> list[str]:
    if not db_path.is_file():
        return []
    conn = connect_db(db_path)
    try:
        return [r[0] for r in conn.execute("SELECT DISTINCT type FROM assets ORDER BY type")]
    finally:
        conn.close()


def error_summary(db_path: Path, limit: int = 8) -> list[str]:
    if not db_path.is_file():
        return []
    conn = connect_db(db_path)
    try:
        return [f"{Path(r[0]).name}: {r[1]}" for r in conn.execute(
            "SELECT path,error FROM bundles WHERE error!='' LIMIT ?", (limit,)
        )]
    finally:
        conn.close()


def _pptr_id(ptr) -> int:
    return int(_attr(ptr, "m_PathID", 0) or 0)


def _attr(obj, attr: str, default=None):
    if isinstance(obj, dict):
        return obj.get(attr, default)
    return getattr(obj, attr, default)


class BundleResolver:
    """Resolve references across separately packaged Unity CABs, even in other folders."""

    def __init__(self, db_path: Path, max_loaded: int = 4):
        self.cabs = {}
        self._loaded: OrderedDict[str, object] = OrderedDict()
        self.max_loaded = max_loaded
        conn = connect_db(db_path)
        try:
            for row in conn.execute("SELECT cab,bundle FROM cabs ORDER BY bundle"):
                self.cabs.setdefault(unity_name(row[0]), row[1])
        finally:
            conn.close()

    def load_bundle(self, filename: str):
        if filename in self._loaded:
            self._loaded.move_to_end(filename)
            return self._loaded[filename]
        import UnityPy

        env = UnityPy.load(filename)
        self._loaded[filename] = env
        if len(self._loaded) > self.max_loaded:
            self._loaded.popitem(last=False)
        return env

    def get_file(self, cab: str, bundle_hint: Optional[str] = None):
        cab_norm = unity_name(cab)
        location = bundle_hint or self.cabs.get(cab_norm)
        if not location:
            raise MissingAsset(f"Missing dependency: {cab}. Scan the game's complete Unity *_Data directory.")
        env = self.load_bundle(location)
        for file in env.assets:
            if unity_name(getattr(file, "name", "")) == cab_norm:
                return file
        if len(env.assets) == 1:
            return env.assets[0]
        raise MissingAsset(f"CAB '{cab}' was not found inside {Path(location).name}.")

    def lookup(self, key: AssetKey):
        file = self.get_file(key.cab, key.bundle)
        result = file.objects.get(key.path_id)
        if result is None:
            raise MissingAsset(f"Object Path ID {key.path_id} not found in CAB {key.cab}.")
        return result

    def resolve(self, owner_reader, ptr):
        """owner_reader is the reader containing this PPtr, NOT its target."""
        path_id = _pptr_id(ptr)
        if path_id == 0:
            return None
        fileid = int(_attr(ptr, "m_FileID", 0) or 0)
        owner_file = owner_reader.assets_file
        if fileid == 0:
            target_file = owner_file
        else:
            external_index = fileid - 1
            externals = owner_file.externals
            if external_index < 0 or external_index >= len(externals):
                raise MissingAsset(f"Invalid external file ID {fileid} (mesh Path ID {path_id}).")
            filename = externals[external_index].path
            name = unity_name(filename)
            if name not in self.cabs:
                raise MissingAsset(
                    f"Unresolved CAB: {name}\nMesh/object Path ID: {path_id}\n"
                    "The reference points outside the scanned assets. "
                    "Choose the game's complete Unity *_Data folder and scan again."
                )
            target_file = self.get_file(name)
        result = target_file.objects.get(path_id)
        if result is None:
            raise MissingAsset(
                f"Missing Path ID {path_id} in {getattr(target_file, 'name', '?')}. "
                "The dependent asset may be absent or have a different game version."
            )
        return result


def _vec3(value, default):
    if value is None:
        return np.asarray(default, dtype=float)
    if hasattr(value, "x"):
        return np.asarray([value.x, value.y, value.z], dtype=float)
    return np.asarray(list(value)[:3], dtype=float)


def _quat4(value):
    if value is None:
        return [0.0, 0.0, 0.0, 1.0]
    if hasattr(value, "w"):
        return [value.x, value.y, value.z, value.w]
    return list(value)[:4]


def local_transform(transform) -> np.ndarray:
    """Unity transform matrix in Unity's left-handed coordinate system."""
    qx, qy, qz, qw = [float(v) for v in _quat4(_attr(transform, "m_LocalRotation"))]
    norm = np.linalg.norm([qw, qx, qy, qz])
    if norm < 1e-12:
        rotation = np.eye(4)
    else:
        rotation = trimesh.transformations.quaternion_matrix([qw/norm, qx/norm, qy/norm, qz/norm])
    scale = np.eye(4)
    scale[:3, :3] = np.diag(_vec3(_attr(transform, "m_LocalScale"), [1, 1, 1]))
    translation = trimesh.transformations.translation_matrix(
        _vec3(_attr(transform, "m_LocalPosition"), [0, 0, 0])
    )
    return translation @ rotation @ scale


# Blender and the glTF ecosystem use right-handed coordinates.
FLIP_X = np.diag([-1.0, 1.0, 1.0, 1.0])


def convert_transform(unity_matrix: np.ndarray) -> np.ndarray:
    return FLIP_X @ unity_matrix @ FLIP_X


def _color_rgba(value):
    try:
        vals = [float(_attr(value, k)) for k in ("r", "g", "b", "a")]
        return [max(0, min(255, round(v * (255 if max(vals) <= 1.00001 else 1)))) for v in vals]
    except Exception:
        return None


def load_material(resolver: BundleResolver, renderer_reader, material_ptr):
    """Extract diffuse texture when possible; unsupported Unity shaders fall back to gray."""
    if not material_ptr or _pptr_id(material_ptr) == 0:
        return None
    try:
        material_reader = resolver.resolve(renderer_reader, material_ptr)
        material = material_reader.parse_as_object()
        props = _attr(material, "m_SavedProperties")
        if props is None:
            return None
        color = None
        for name, c in _attr(props, "m_Colors", []) or []:
            if str(name).lower().strip() in {"_color", "_basecolor"}:
                color = _color_rgba(c)
                break
        entries = []
        for name, tex_env in _attr(props, "m_TexEnvs", []) or []:
            s = str(name).lower()
            # Only color textures, not normals/roughness/etc.
            rank = 0 if any(x in s for x in ("maintex", "basemap", "albedo", "basecolor", "diffuse")) else 1
            if any(x in s for x in ("bump", "normal", "metal", "rough", "occl", "mask")):
                continue
            entries.append((rank, name, _attr(tex_env, "m_Texture")))
        entries.sort(key=lambda e: e[0])
        for _rank, _name, ptr in entries:
            if _pptr_id(ptr) == 0:
                continue
            try:
                reader = resolver.resolve(material_reader, ptr)
                image = reader.parse_as_object().image
                if image is not None:
                    # Avoid lazy image references to an evicted UnityPy environment.
                    return PBRMaterial(
                        name=str(_attr(material, "m_Name", "UnityMaterial")),
                        baseColorTexture=image.convert("RGBA").copy(),
                        baseColorFactor=color or [255, 255, 255, 255],
                    )
            except Exception:
                continue
        return PBRMaterial(
            name=str(_attr(material, "m_Name", "UnityMaterial")),
            baseColorFactor=color or [190, 195, 205, 255],
        )
    except Exception:
        return None


def decode_mesh(reader, materials=None) -> list[trimesh.Trimesh]:
    """UnityPy MeshHandler supports compressed meshes, submeshes, UVs, and normals."""
    from UnityPy.helpers.MeshHelper import MeshHandler

    data = reader.parse_as_object()
    handler = MeshHandler(data)
    handler.process()
    if not handler.m_Vertices:
        return []
    vertices = np.asarray(handler.m_Vertices, dtype=np.float64)
    if vertices.ndim != 2 or vertices.shape[1] < 3:
        raise ValueError("Mesh has invalid vertex data")
    vertices = vertices[:, :3].copy()
    vertices[:, 0] *= -1  # Unity (LH) -> glTF / Blender (RH)
    vertices = np.nan_to_num(vertices, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
    normals = None
    if handler.m_Normals is not None and len(handler.m_Normals) == len(vertices):
        normals = np.asarray(handler.m_Normals, dtype=float)[:, :3].copy()
        normals[:, 0] *= -1
    uvs = None
    if handler.m_UV0 is not None and len(handler.m_UV0) == len(vertices):
        uvs = np.asarray(handler.m_UV0, dtype=float)[:, :2].copy()
    colors = None
    if handler.m_Colors is not None and len(handler.m_Colors) == len(vertices):
        colors = np.clip(np.asarray(handler.m_Colors, dtype=float)[:, :4] * 255, 0, 255).astype(np.uint8)
    pieces = []
    for i, group in enumerate(handler.get_triangles()):
        if not group:
            continue
        faces = np.asarray(group, dtype=np.int64)
        if faces.ndim != 2 or faces.shape[1] != 3:
            continue
        faces = faces[:, ::-1].copy()  # Reverse winding after mirroring x
        good = (faces >= 0).all(axis=1) & (faces < len(vertices)).all(axis=1)
        faces = faces[good]
        if not len(faces):
            continue
        mesh = trimesh.Trimesh(vertices=vertices, faces=faces, process=False)
        if normals is not None:
            try:
                mesh.vertex_normals = normals
            except Exception:
                pass
        mat = materials[i] if materials is not None and i < len(materials) else None
        if uvs is not None:
            mesh.visual = TextureVisuals(uv=uvs.copy(), material=mat or PBRMaterial())
        elif colors is not None:
            mesh.visual.vertex_colors = colors
        elif mat is not None:
            mesh.visual = TextureVisuals(material=mat)
        mesh.metadata["submesh"] = i
        pieces.append(mesh)
    return pieces


@dataclass(frozen=True)
class MeshLink:
    source: str
    path_id: Optional[int]
    asset: Optional[AssetKey] = None
    issue: str = ""


@dataclass(frozen=True)
class HierarchyRow:
    depth: int
    name: str
    path_id: int
    components: tuple[str, ...]
    meshes: tuple[MeshLink, ...] = ()


class SceneExtractor:
    """Build a *static* trimesh.Scene from Unity meshes and GameObject hierarchies."""

    def __init__(self, resolver: BundleResolver):
        self.resolver = resolver
        self.messages: list[str] = []
        self._seen = set()
        self.scene = trimesh.Scene()
        self.geometry_count = 0
        self.node_count = 0
        self.hierarchy: list[HierarchyRow] = []
        self.empty_references: list[str] = []

    def _build_reader(self, key: AssetKey):
        self._root_key = key
        reader = self.resolver.lookup(key)
        self._root_file = reader.assets_file
        return reader

    def _mesh_key(self, reader):
        cab = unity_name(reader.assets_file.name)
        # A local mesh belongs to the selected bundle even if several bundles
        # contain identically named serialized files and identical Path IDs.
        bundle = (self._root_key.bundle if reader.assets_file is self._root_file
                  else self.resolver.cabs[cab])
        try:
            name = reader.peek_name()
        except Exception:
            name = None
        return AssetKey(bundle, cab, reader.path_id, "Mesh", name or f"Mesh_{reader.path_id}")

    def _add_mesh(self, mesh_reader, label: str, unity_xform: np.ndarray, material_ptrs=None, renderer_reader=None):
        mats = None
        if renderer_reader and material_ptrs:
            mats = [load_material(self.resolver, renderer_reader, ptr) for ptr in material_ptrs]
        try:
            pieces = decode_mesh(mesh_reader, mats)
        except Exception as e:
            issue = f"Failed mesh {label}: {type(e).__name__}: {e}"
            self.messages.append(issue)
            return issue
        if not pieces:
            issue = f"{label}: the referenced mesh contains no readable triangles."
            self.messages.append(issue)
            return issue
        for i, mesh in enumerate(pieces):
            idx = self.geometry_count
            self.scene.add_geometry(
                mesh,
                geom_name=f"{label}_sub{i}_{idx}",
                node_name=f"{label}_sub{i}_{idx}",
                transform=convert_transform(unity_xform),
            )
            self.geometry_count += 1
        return ""

    def _visit_game_object(self, reader, parent_matrix, depth=0, *, hierarchy_only=False):
        if depth > 100 or self.node_count > 3000:
            self.messages.append("Object hierarchy too deep/large; stopped traversing.")
            return
        fingerprint = (unity_name(reader.assets_file.name), reader.path_id)
        if fingerprint in self._seen:
            return
        self._seen.add(fingerprint)
        self.node_count += 1
        game_object = reader.parse_as_object()
        obj_name = str(_attr(game_object, "m_Name", f"GameObject_{reader.path_id}"))
        components = []
        labels = []
        links = []
        for pair in _attr(game_object, "m_Component", []) or []:
            try:
                ptr = (pair[1] if isinstance(pair, (tuple, list))
                       else _attr(pair, "component", _attr(pair, "m_Component", pair)))
                if not _pptr_id(ptr):
                    continue
                component_reader = self.resolver.resolve(reader, ptr)
            except Exception as e:
                self.messages.append(f"{obj_name}: unresolved component: {e}")
                continue
            typ = component_reader.type.name
            labels.append(f"{typ} #{component_reader.path_id}")
            # Custom MonoBehaviour payloads can lack type trees. Reading just
            # the standard header then fails UnityPy's byte-count check.
            # Keep strict reads for geometry and never deserialize scripts.
            if typ not in ("Transform", "RectTransform", "MeshFilter", "SkinnedMeshRenderer",
                           "MeshRenderer", "MeshCollider"):
                continue
            if hierarchy_only and typ == "MeshRenderer":
                continue
            try:
                components.append((typ, component_reader, component_reader.parse_as_object()))
            except Exception as e:
                source = f"{typ} #{component_reader.path_id}"
                self.messages.append(f"{obj_name}: cannot read {source}: {e}")
                if typ in ("MeshFilter", "SkinnedMeshRenderer", "MeshCollider"):
                    links.append(MeshLink(source, None, issue=f"Unreadable component: {e}"))
        transform_info = next(((r, d) for typ, r, d in components if typ in ("Transform", "RectTransform")), None)
        own_matrix = parent_matrix
        if transform_info:
            _trans_reader, transform = transform_info
            own_matrix = parent_matrix @ local_transform(transform)
        mesh_renderer = next(((r, d) for typ, r, d in components if typ == "MeshRenderer"), None)
        for typ, owner, data in components:
            if typ not in ("MeshFilter", "SkinnedMeshRenderer", "MeshCollider"):
                continue
            source = f"{typ} #{owner.path_id}"
            mesh_ptr = _attr(data, "m_Mesh")
            mesh_id = _pptr_id(mesh_ptr)
            if not mesh_id:
                reason = ("No saved mesh assigned (m_Mesh Path ID 0)."
                          if mesh_ptr is not None else "Mesh field unavailable.")
                links.append(MeshLink(source, None, issue=reason))
                if typ != "MeshCollider":
                    self.empty_references.append(f"{obj_name}: {source}: {reason}")
                continue
            try:
                mesh_reader = self.resolver.resolve(owner, mesh_ptr)
                if mesh_reader.type.name != "Mesh":
                    raise MissingAsset(f"Expected Mesh, found {mesh_reader.type.name}.")
                mesh_key = self._mesh_key(mesh_reader)
            except Exception as e:
                links.append(MeshLink(source, mesh_id, issue=str(e)))
                self.messages.append(f"{obj_name}: {source} mesh #{mesh_id}: {e}")
                continue
            # A collider is useful on its own but is not part of the visual model.
            if hierarchy_only or typ == "MeshCollider":
                links.append(MeshLink(source, mesh_id, mesh_key))
                continue
            renderer_reader, renderer = ((owner, data) if typ == "SkinnedMeshRenderer"
                                         else mesh_renderer or (None, None))
            try:
                issue = self._add_mesh(mesh_reader, obj_name, own_matrix,
                                       _attr(renderer, "m_Materials", []), renderer_reader)
            except Exception as e:
                issue = f"{obj_name}: {source} mesh #{mesh_id}: {e}"
                self.messages.append(issue)
            links.append(MeshLink(source, mesh_id, mesh_key, issue))
            if not issue and typ == "SkinnedMeshRenderer":
                self.messages.append("SkinnedMeshRenderer: static bind/rest-pose geometry only (no rig/animation).")
        self.hierarchy.append(HierarchyRow(depth, obj_name, reader.path_id, tuple(labels), tuple(links)))
        if transform_info:
            trans_reader, transform = transform_info
            for child_ptr in _attr(transform, "m_Children", []) or []:
                if not _pptr_id(child_ptr):
                    continue
                try:
                    child_trans_reader = self.resolver.resolve(trans_reader, child_ptr)
                    child_trans = child_trans_reader.parse_as_object()
                    child_go_ptr = _attr(child_trans, "m_GameObject")
                    child_go_reader = self.resolver.resolve(child_trans_reader, child_go_ptr)
                    if child_go_reader:
                        self._visit_game_object(child_go_reader, own_matrix, depth+1, hierarchy_only=hierarchy_only)
                except Exception as e:
                    self.messages.append(f"{obj_name}: missing child: {e}")

    def preview_game_object(self, key: AssetKey, *, hierarchy_only=False):
        """Return a 3D scene when possible, or the actual hierarchy for inspection."""
        self._visit_game_object(self._build_reader(key), np.eye(4), hierarchy_only=hierarchy_only)
        warnings = list(dict.fromkeys(self.messages))
        if self.geometry_count:
            return "scene", self.scene, warnings
        warnings.extend(self.empty_references)
        if not hierarchy_only:
            warnings.insert(0, "No 3D triangles were loaded. Showing the GameObject hierarchy.")
        return "hierarchy", self.hierarchy, warnings

    def extract(self, key: AssetKey):
        reader = self._build_reader(key)
        identity = np.eye(4)
        if key.type == "Mesh":
            self._add_mesh(reader, key.name, identity)
        elif key.type == "GameObject":
            self._visit_game_object(reader, identity)
        elif key.type in ("MeshFilter", "MeshRenderer", "SkinnedMeshRenderer"):
            obj = reader.parse_as_object()
            go_ptr = _attr(obj, "m_GameObject")
            if not _pptr_id(go_ptr):
                raise MissingAsset("Selected component does not reference a GameObject.")
            go_reader = self.resolver.resolve(reader, go_ptr)
            self._visit_game_object(go_reader, identity)
        else:
            raise ValueError(f"{key.type} is not a 3D asset. Select a Mesh or GameObject.")
        if self.geometry_count == 0:
            details = "\n".join(dict.fromkeys(self.messages + self.empty_references))
            raise MissingAsset(
                f"No triangles could be extracted from '{key.name}' ({key.type}) "
                f"in {Path(key.bundle).name}.\n\n"
                + (details or
                   "This object may be a prefab or metadata-only GameObject; "
                   "its visible meshes may live in other assets or be added at runtime.")
                + "\n\nTry View hierarchy or Type = Mesh to look for separately stored geometry. "
                "If dependent assets are missing, scan the game's complete Unity *_Data folder."
            )
        return self.scene, list(dict.fromkeys(self.messages))


def decode_texture_image(reader):
    """Decode Texture2D / Sprite pixels and detach them from UnityPy's bundle lifetime.

    UnityPy normally exposes a PIL Image through its image property. External
    streaming resources or unsupported texture codecs can cause decoding to fail.
    """
    if reader.type.name not in IMAGE_TYPES:
        raise ValueError(f"{reader.type.name} is not a texture or sprite")
    try:
        image = reader.parse_as_object().image
        if image is None:
            raise ValueError("This texture has no readable pixels")
        image.load()
        return image.copy()
    except Exception as exc:
        raise ValueError(
            f"Cannot decode {reader.type.name} pixels: {exc}. "
            "The texture might use an unsupported compression format or external stream data."
        ) from exc


def export_png(image, target: str | Path) -> None:
    """Save original-size decoded texture pixels as PNG, without modifying game files.

    Atomic replacement avoids leaving half-written exports. RGBA, grayscale,
    palette transparency and 16-bit grayscale images are kept where supported.
    """
    if image is None:
        raise ValueError("Cannot export PNG: no decoded texture image")
    output = Path(target)
    if output.suffix.lower() != ".png":
        raise ValueError("PNG export requires a .png output filename")
    output.parent.mkdir(parents=True, exist_ok=True)
    if image.mode not in {"1", "L", "LA", "P", "RGB", "RGBA", "I", "I;16", "I;16B", "I;16L"}:
        image = image.convert("RGBA")
    fd, path = tempfile.mkstemp(prefix="skaterxl_tex_", suffix=".png", dir=str(output.parent))
    os.close(fd)
    try:
        image.save(path, format="PNG")
        with open(path, "rb") as check:
            if check.read(8) != b"\x89PNG\r\n\x1a\n":
                raise RuntimeError("PNG encoder did not produce a valid PNG header")
        os.replace(path, output)
    finally:
        if os.path.exists(path):
            os.unlink(path)


def export_glb(scene: trimesh.Scene, target: str | Path) -> None:
    if not scene.geometry:
        raise ValueError("The scene is empty; refusing to export an empty GLB")
    output = Path(target)
    output.parent.mkdir(parents=True, exist_ok=True)
    # Atomic: don't leave a corrupted export if the user cancels/retries.
    fd, path = tempfile.mkstemp(prefix="skaterxl_", suffix=".glb", dir=str(output.parent))
    os.close(fd)
    try:
        scene.export(path, file_type="glb")
        if os.path.getsize(path) < 128:
            raise RuntimeError("GLB export unexpectedly small")
        os.replace(path, output)
    finally:
        if os.path.exists(path):
            os.unlink(path)


def export_fbx(scene: trimesh.Scene, output: str | Path, blender_exe: str | Path, converter: Path) -> None:
    blender = Path(blender_exe)
    if not blender.is_file():
        raise FileNotFoundError(f"Blender not found: {blender}")
    target = Path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    # os.replace requires source and destination on the same volume.
    with tempfile.TemporaryDirectory(prefix="meab_fbx_", dir=target.parent.resolve()) as tmp:
        input_glb = Path(tmp) / "source.glb"
        intermediate_fbx = Path(tmp) / "result.fbx"
        export_glb(scene, input_glb)
        cmd = [str(blender), "--background", "--factory-startup", "--python", str(converter),
               "--", str(input_glb), str(intermediate_fbx)]
        result = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=300)
        if result.returncode != 0 or not intermediate_fbx.is_file() or intermediate_fbx.stat().st_size == 0:
            msg = (result.stderr or "")[-2500:] + "\n" + (result.stdout or "")[-2500:]
            raise RuntimeError("Blender FBX conversion failed:\n" + msg)
        os.replace(intermediate_fbx, target)


def find_blender_exe() -> Optional[str]:
    import shutil
    via_path = shutil.which("blender")
    if via_path:
        return via_path
    if os.name == "nt":
        base = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Blender Foundation"
        if base.is_dir():
            options = sorted(base.glob("Blender */blender.exe"), reverse=True)
            if options:
                return str(options[0])
    return None
