"""Regenerate zerog.json after editing module.json or any package file."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CATEGORIES = ("Themes", "Sounds", "Widgets", "Vehicle Specific", "Driving", "Models", "Navigation", "Hardware",
              "Connectivity", "Utilities", "System", "Developer Tools")


def tools(checkout):
  sys.path.insert(0, str(checkout))
  from openpilot.starpilot.galaxy import zerog as zg
  from openpilot.starpilot.galaxy import zerog_source as src
  if not all(Path(module.__file__).resolve().is_relative_to(checkout) for module in (zg, src)):
    raise ValueError("Use a StarPilot checkout with ZeroG support")

  return zg, src


def drive_events(item):
  events = item.get("port", {}).get("extension", {}).get("service", {}).get("events", [])
  return any(event in events for event in (
    "aol_engage", "aol_disengage", "longitudinal_engage", "longitudinal_disengage",
    "lead_acquired", "lead_lost", "lead_departure", "stop_confirmed", "green_light",
    "slc_detected", "slc_confirmation_requested", "slc_confirmed",
  ))


def studio_features(item):
  service = item.get("port", {}).get("extension", {}).get("service", {})
  return (item.get("optionalDepends") or any(v.startswith(("^", "~")) for v in item.get("depends", {}).values())
          or any(row.get("type") in ("text", "secret") for row in item.get("settings", []))
          or bool({"can", "publish", "subscribe"} & service.keys()))


def release_api(checkout, modules):
  path = checkout / "openpilot/starpilot/zerog_api.json"
  if not checkout.is_dir():
    raise ValueError(f"StarPilot checkout not found at {checkout}")
  if not path.is_file():
    raise ValueError("This checkout has no ZeroG API. Choose a release with ZeroG support.")
  api = json.loads(path.read_bytes())
  if type(api) is not dict or any(type(v) is not int for v in api.values()):
    raise ValueError("Invalid ZeroG API list in this checkout")
  # Older readers reject the whole catalog before identifying the unsupported module.
  for item in modules:
    port = item.get("port", {})
    hooks = "Hooks2" if port.get("hooks") == 2 else "Hooks"
    radar = "Radar2" if port.get("radar") == 2 else "Radar"
    needs = {"DriveEvents": drive_events(item), "Workers": port.get("extension", {}).get("workers"), "HeadPose": "head_pose" in port.get("extension", {}).get("access", []),
             "Studio": studio_features(item), "Extensions": port.get("extension"), hooks: port.get("hooks"),
             "System": port.get("system"), radar: port.get("radar"), "ExternalPort": port,
             "Relationships": item.get("depends") or item.get("conflicts"), "StarBoard": item.get("starboard"),
             "RequiredProvider": item.get("requiredProvider")}
    for name, used in needs.items():
      if used and api.get(name) != 1:
        feature = f"{name[:-1]} API 2" if name in ("Hooks2", "Radar2") else f"{name} API 1"
        raise ValueError(f"{item['id']} requires {feature}. This checkout doesn't support it.")
  return api


def check_catalog(checkout, index, draft=None):
  from graphlib import CycleError, TopologicalSorter

  api = release_api(checkout, index["modules"])
  zg, src = tools(checkout)
  source = {"host": "github", "project": "local", "commit": "0" * 40, "branch": "main"}
  prefix = zg.raw_url(source, "")

  def get(link, size):
    if not link.startswith(prefix):
      raise ValueError("Unexpected file location")
    path = Path(link[len(prefix):])
    folder = draft.parent.parent if draft and path.parts[:2] == ("modules", draft.name) else root
    data = (folder / path).read_bytes()
    if len(data) != size:
      raise ValueError("File changed during validation")
    return data

  catalog = zg.read_catalog(source, index, get)
  if len(zg.encode(catalog)) > 512 * 1024:
    raise ValueError("Catalog is too large after adding previews")
  packages = {p["id"]: dict(p, source="local", enabled=True) for p in catalog["packages"]}
  try:
    TopologicalSorter({name: p.get("depends", {}) for name, p in packages.items()}).prepare()
  except CycleError as exc:
    raise ValueError("Circular dependency: " + " → ".join(exc.args[1])) from exc
  for package in packages.values():
    package["assets"] = {f["path"]: {} for f in package["files"] if f["path"] in zg.LIMITS}
  with tempfile.TemporaryDirectory() as temp:
    for name, item in packages.items():
      try:
        # Only require packages that a fresh install of this module actually needs.
        group = {}
        pending = [name]
        while pending:
          key = pending.pop()
          if key in packages and key not in group:
            group[key] = packages[key]
            pending.extend(group[key].get("depends", {}))
        # Cross-source code is never fetched or executed by the checker.
        local = json.loads(json.dumps(list(group.values())))
        for entry in local:
          entry["settingValues"] = {row["id"]: row["default"] for row in entry.get("settings", [])}
          ext = entry.get("port", {}).get("extension", {})
          for pin in ext.pop("imports", {}).values():
            print(f"{name} requires {pin['source']} {pin['version']} on the device")
        zg.resolve(local)
        if sum(p["kind"] == "Port" for p in group.values()) > 1 and api.get("CombinedPorts") != 1:
          raise ValueError("Use a StarPilot release with combined ZeroG builds for these dependencies")
        if item["kind"] == "Port":
          if item["port"].get("extension"):
            folder = draft if draft and draft.name == name else root / "modules" / name
            plan = zg.native.extensions.check(item, folder / "files/extension", lambda target: (checkout / target).read_bytes())
            for target in plan["skipped"]:
              print(f"{name} skips optional target {target} on this release")
          if item["base"] != src.revision(checkout, "HEAD") and (api.get("SystemRebuild") != 1 or not zg.compat.rebuildable(item)):
            raise ValueError("Rebuild this port for the target StarPilot commit")
          zg.check_inputs(item)
          limit = zg.native.MAX_SYSTEM_SOURCE if item.get("port", {}).get("system") else zg.native.MAX_SOURCE
          if item["size"] > limit:
            raise ValueError("Port is too large")
        for f in item["files"]:
          path = f["path"]
          if path.startswith("pictures/"):
            continue
          raw = get(prefix + "modules/" + name + "/files/" + path, f["size"])
          if zg.digest(raw) != f["sha256"]:
            raise ValueError(f"{path} changed during validation")
          if item["kind"] == "Port":
            getattr(src, "validate_payload", src.validate_text)(path, raw)
            if hasattr(zg.native, "policy"):
              original = checkout / path
              zg.native.policy.review(path, original.read_bytes() if path in item["requires"] and original.is_file() else None, raw)
            if item["port"].get("extension") and path.startswith("extension/"):
              continue
            if item["port"].get("hooks"):
              skipped = zg.native.zerog_hooks.check(item["port"]["targets"], raw, lambda target: (checkout / target).read_bytes())
              for target in skipped or ():
                print(f"{name} skips optional target {target} on this release")
              continue
            if item["port"].get("radar"):
              continue
            row = src.git(checkout, "ls-tree", "HEAD", "--", path)
            if row and path not in item["requires"]:
              raise ValueError(f"Missing replacement pin for {path}")
            if row and row.split()[2].decode() != item["requires"][path]:
              if item["base"] == src.revision(checkout, "HEAD") or not zg.compat.rebuildable(item):
                raise ValueError(f"Incorrect replacement pin for {path}")
              try:
                old = src.git(checkout, "cat-file", "blob", item["requires"][path], env=dict(os.environ, GIT_NO_LAZY_FETCH="1"))
              except subprocess.CalledProcessError:
                print(f"{path} needs the original StarPilot file. Check this merge on the device.")
                continue
              current = src.git(checkout, "show", "HEAD:" + path)
              raw = zg.native.merge_file(checkout, Path(temp), path, old, current, raw, f"Cannot merge {path} with this release")
              src.validate_payload(path, raw)
            if item.get("port", {}).get("system"):
              from openpilot.starpilot.software import zerog_system
              if path == "opendbc_repo/opendbc/car/car.capnp" and hasattr(src, "registry"):
                src.registry.number(item["port"].get("safetyMode"), src.git(checkout, "show", "HEAD:" + path), raw)
              if path in (src.BOARD_MAIN, zerog_system.MANAGER):
                zerog_system.check_replacement(path, src.git(checkout, "show", "HEAD:" + path), raw)
            elif path == src.BOARD_MAIN:
              src.check_board_startup(src.git(checkout, "show", "HEAD:" + path), raw)
          elif item["kind"] == "Source":
            if path.endswith((".py", ".toml", ".csv", ".json")):
              src.validate_text(path, raw)
          else:
            zg.validate_asset(path, raw, Path(temp), lambda: True)
      except ModuleNotFoundError:
        raise
      except Exception as e:
        raise ValueError(f"{name}: {e}") from e
      print(f"{name} {item['version']} passed local checks")


def system_module(args, temp):
  # Read the feature as Git data. Only import tools from the trusted release checkout.
  repo = args.starpilot
  zg, src = tools(repo)
  if not re.fullmatch(zg.SLUG, args.system):
    raise ValueError("Give --system a module ID, without a path")
  destination = root / "modules" / args.system
  if destination.exists() or destination.is_symlink():
    raise ValueError(f"{destination} already exists. Use a new module ID or move the existing folder first.")
  target = src.revision(repo, "HEAD")
  try:
    tip = src.revision(repo, args.revision)
    base = src.git(repo, "merge-base", target, tip).decode().strip()
  except subprocess.CalledProcessError as exc:
    raise ValueError("Fetch the feature branch and its shared history into the StarPilot checkout first") from exc
  if base == tip:
    raise ValueError("No new commits. Leave the release checked out and use --from with your feature branch.")
  layer = temp / "source" / args.system
  report = src.export(repo, base, tip, layer, runtime_only=True)
  if report["deleted"]:
    raise ValueError("System modules cannot delete release files. Review " + ", ".join(report["deleted"]))
  for path in report["developmentOnly"]:
    print(f"Left in the source repo: {path}")
  info = json.loads((layer / "module.json").read_bytes())
  metadata = temp / "metadata.json"
  metadata.write_bytes(zg.encode({key: info[key] for key in ("id", "name", "author", "description", "version")}))
  draft = temp / "modules" / args.system
  draft.parent.mkdir()
  src.pack_port(repo, [layer], draft, metadata, args.platform, args.dashcam, [], system=True)
  if json.loads((draft / "module.json").read_bytes())["base"] != target:
    raise ValueError("StarPilot changed during packaging. Run this command again.")
  return draft


def check_featured(repo):
  # Only the explicit submission check goes online. Never send Git credentials or follow redirects.
  from http.client import HTTPSConnection, HTTPException
  from urllib.parse import quote
  if not repo:
    remote = subprocess.run(["git", "--no-optional-locks", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
                             "config", "--local", "--get", "remote.origin.url"], cwd=root, text=True, capture_output=True)
    repo = remote.stdout.strip()
  match = re.fullmatch(r"(?:(?:https://|ssh://git@)(github|gitlab)\.com/|git@(github|gitlab)\.com:)(.+)", repo)
  if not match:
    raise ValueError("Use a public GitHub or GitLab origin or pass --repo with its HTTPS URL, without credentials.")
  github = (match[1] or match[2]) == "github"
  project = match[3].rstrip("/").removesuffix(".git")
  parts = project.split("/")
  if not 2 <= len(parts) <= (2 if github else 6) or not all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}", p) for p in parts):
    raise ValueError("Use the repository URL without credentials, branch or file path.")
  connection = HTTPSConnection("api.github.com" if github else "gitlab.com", timeout=8)
  try:
    path = "/repos/" + project if github else "/api/v4/projects/" + quote(project, safe="") + "/issues?per_page=1"
    connection.request("GET", path, headers={"User-Agent": "ZeroG-Featured-Check"})
    response = connection.getresponse()
    if response.status != 200:
      raise ValueError(f"Could not check the public repo (HTTP {response.status}). Check the URL or retry later.")
    info = json.loads(response.read(131072))
  except (OSError, HTTPException, json.JSONDecodeError) as exc:
    raise ValueError("Could not verify the issue tracker. Check the connection and retry.") from exc
  finally:
    connection.close()
  if github:
    enabled = isinstance(info, dict) and info.get("has_issues") is True and not (info.get("archived") or info.get("disabled"))
  else:
    enabled = isinstance(info, list)
  if not enabled:
    raise ValueError("Enable public Issues in your repo or supply a public Discord username for each featured package.")


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--check", action="store_true", help="Validate without writing the catalog")
parser.add_argument("--only", action="append", metavar="ID", help="Check or emit one module and its dependencies. Repeat for more.")
parser.add_argument("--featured", action="store_true", help="Check the repo’s public issue tracker for submissions without a Discord username")
parser.add_argument("--repo", help="Public GitHub or GitLab repo URL for --featured (defaults to the local origin)")
parser.add_argument("--check-manifest", action="store_true", help="Validate a single edited module.json from stdin without writing it")
parser.add_argument("--emit", action="store_true", help="Write only the generated catalog to stdout")
parser.add_argument("--starpilot", type=Path, help="Check against a trusted local StarPilot checkout before writing the catalog")
parser.add_argument("--draft", action="store_true", help="Create just the System module and leave zerog.json alone")
parser.add_argument("--system", metavar="ID", help="Create a new System module from committed changes without modifying your branch")
parser.add_argument("--from", dest="revision", metavar="REF", help="Feature branch or commit available in the trusted StarPilot checkout")
parser.add_argument("--platform", action="append", default=[], help="A vehicle to check, repeat for each supported platform")
parser.add_argument("--dashcam", action="store_true", help="Require Dashcam Mode for the listed vehicles")
args = parser.parse_args()
if args.repo and not args.featured:
  parser.error("Use --repo with --featured")
if args.check_manifest and not (args.check and args.starpilot and len(args.only or []) == 1 and not args.emit):
  parser.error("Use --check-manifest with --starpilot, --check and one --only ID")
if args.only and not (args.emit or args.check):
  parser.error("Use --only with --emit or --check. Always publish the complete catalog.")
if args.starpilot:
  args.starpilot = args.starpilot.resolve()
if args.system is not None:
  if args.check or args.emit:
    parser.error("Use --system separately from --check and --emit")
  if not args.starpilot or not args.revision:
    parser.error("Use --system ID with --starpilot PATH and --from REF")
elif args.revision or args.platform or args.dashcam or args.draft:
  parser.error("Use --system ID with these options")
root = Path(__file__).resolve().parent
if (root / "modules").is_symlink():
  raise ValueError("The modules directory cannot be a symlink")
index = {"format": 1, "name": "Stream to NVR", "modules": []}
formats = {}


def editions():
  """Keep the original directory for older clients, with newer APIs in separate groups."""
  # A module and its required dependencies must be visible to the same readers.
  for _ in index["modules"]:
    previous = formats.copy()
    for item in index["modules"]:
      key = item["id"]
      formats[key] = max([formats[key], *(formats.get(dep, 1) for dep in item.get("depends", {}))])
    if previous == formats:
      break
  groups = {}
  for item in index["modules"]:
    level = formats[item["id"]]
    groups.setdefault(level, []).append(item)
  if len(groups) < 2:
    return index
  levels = sorted(groups)
  # Keep all pre-Radar 2 modules together for deployed extension clients.
  base = max((v for v in levels if v <= 10), default=levels[0])
  if base == levels[-1]:
    return index
  legacy = [item for item in index["modules"] if formats[item["id"]] <= base]
  return dict(index, format=base, modules=legacy,
              editions=[{"format": v, "modules": groups[v]} for v in levels if v > base])


def add_module(manifest):
  index["format"] = 1
  files = manifest.parent / "files"
  if files.is_symlink() or manifest.is_symlink() or manifest.parent.is_symlink():
    raise ValueError(f"Symlinks are unsupported in {manifest}")
  try:
    edited = args.check_manifest and manifest.parent.name == args.only[0]
    item = json.loads(sys.stdin.buffer.read() if edited else manifest.read_bytes())
  except json.JSONDecodeError as error:
    raise ValueError(f"{manifest.parent.name}/module.json line {error.lineno} column {error.colno}: {error.msg}") from error
  if not isinstance(item, dict) or manifest.parent.name != item.get("id"):
    raise ValueError(f"Folder and ID must match for {manifest}")
  if "discord" in item and not (isinstance(item["discord"], str) and re.fullmatch(r"(?!.*\.\.)[a-z0-9_.]{2,32}", item["discord"])):
    raise ValueError(f"Use your Discord username without the @ in {manifest}")
  if type(item.get("issues", False)) is not bool:
    raise ValueError(f"Set issues to true if your repo accepts bug reports in {manifest}")
  labels = item.get("categories", [])
  if not (isinstance(labels, list) and len(labels) <= 3 and all(v in CATEGORIES for v in labels) and len(set(labels)) == len(labels)):
    raise ValueError(f"Choose up to three different categories in {manifest} from {', '.join(CATEGORIES)}")
  tested = item.get("testedOn", [])
  if (type(tested) is not list or len(tested) > 32 or
      not all(isinstance(v, str) and len(v) <= 24 and re.fullmatch(r"[1-9][0-9]*[.][0-9]+[.][0-9]+", v) for v in tested) or
      len(set(tested)) != len(tested)):
    raise ValueError(f"Expected unique StarPilot release numbers in testedOn in {manifest}")
  if "requiredProvider" in item:
    if item["requiredProvider"] != "konik":
      raise ValueError(f"Unsupported cloud provider requirement in {manifest}")
    index["format"] = max(2, index["format"])
  if "hooks" in item:
    if "port" in item:
      raise ValueError(f"Use hooks or port, not both in {manifest}")
    targets = item.pop("hooks")
    advanced = isinstance(targets, dict) and any("@" in k or isinstance(v, dict) for k, v in targets.items())
    item["port"] = {"hooks": 2 if advanced else 1, "targets": targets, "platforms": [], "dashcam": False, "firmware": {}}
  if "extension" in item:
    port = item.setdefault("port", {"platforms": [], "dashcam": False, "firmware": {}})
    if "extension" in port:
      raise ValueError("Declare extension only once")
    port["extension"] = item.pop("extension")
  if "port" in item:
    port = item["port"]
    system = isinstance(port, dict) and port.get("system") is True
    fields = {"platforms", "dashcam", "firmware"} | ({"system"} if system else set())
    extension = isinstance(port, dict) and "extension" in port
    if extension:
      fields.add("extension")
      spec = port["extension"]
      if (not isinstance(spec, dict) or type(spec.get("version")) is not int or spec["version"] != 1 or
          type(spec.get("access")) is not list):
        raise ValueError(f"Use extension version 1 with declared access in {manifest}")
      index["format"] = max(15 if drive_events(item) else 14 if spec.get("workers") else 13 if "head_pose" in spec["access"] else 10, index["format"])
    standalone = extension and not (system or port["platforms"] or port["firmware"])
    radar = isinstance(port, dict) and "radar" in port
    hooks = isinstance(port, dict) and "hooks" in port
    if hooks:
      fields.update(("hooks", "targets"))
      targets = port.get("targets")
      if (type(port["hooks"]) is not int or port["hooks"] not in (1, 2) or system or radar or item.get("requires") or item.get("base") or
          port.get("platforms") or port.get("dashcam") or port.get("firmware") or type(targets) is not dict or not 1 <= len(targets) <= 64 or
          any(":" not in k for k in targets)):
        raise ValueError(f"Use a target-to-handler mapping and no release pins or firmware in {manifest}")
      toggles = {row["id"] for row in item.get("settings", []) if row["type"] == "toggle"}
      for target, value in targets.items():
        opts = {"handler": value} if isinstance(value, str) else value
        if (type(opts) is not dict or opts.keys() - {"handler", "priority", "optional", "when"} or
            not isinstance(opts.get("handler"), str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,79}", opts["handler"]) or
            not re.fullmatch(r"[^@]+(?:@(get|set|async))?", target) or type(opts.get("optional", False)) is not bool or
            type(opts.get("priority", 0)) is not int or abs(opts.get("priority", 0)) > 100 or
            ("when" in opts and opts["when"] not in toggles) or (port["hooks"] == 1 and ("@" in target or not isinstance(value, str)))):
          raise ValueError(f"Invalid hook declaration for {target} in {manifest}")
      index["format"] = max(index["format"], 9 if port["hooks"] == 2 else 8)
    if radar:
      fields.add("radar")
      if (type(port["radar"]) is not int or port["radar"] not in (1, 2) or system or item.get("requires") or item.get("base")
          or port.get("firmware") or not (files / "radar.py").is_file()):
        raise ValueError(f"Use radar.py and Radar API 1 or 2 without release pins or firmware in {manifest}")
      index["format"] = max(11 if port["radar"] == 2 else 7, index["format"])
    if system and "safetyMode" in port:
      fields.add("safetyMode")
      mode = port["safetyMode"]
      if (not isinstance(mode, str) or len(mode) > 48 or not re.fullmatch("[a-z][a-z0-9]*(?:_[a-z][a-z0-9]*)*", mode) or
          not port.get("firmware")):
        raise ValueError(f"Invalid new safety mode in {manifest}")
      index["format"] = max(6, index["format"])
    if (item.get("experimental") is not True or item.get("deleted") or
        (not hooks and not radar and not standalone and not re.fullmatch("[a-f0-9]{40}", item.get("base", ""))) or not isinstance(port, dict) or
        set(port) != fields or type(port["dashcam"]) is not bool or
        not isinstance(port["platforms"], list) or len(port["platforms"]) > 64 or
        (not hooks and not standalone and not port["platforms"] and (not system or port["dashcam"] or port["firmware"])) or
        not all(isinstance(v, str) and re.fullmatch("[A-Z0-9_]{1,96}", v) for v in port["platforms"]) or
        len(set(port["platforms"])) != len(port["platforms"]) or
        not isinstance(port["firmware"], dict) or len(port["firmware"]) > 6 or
        not all(isinstance(v, str) and re.fullmatch("[a-f0-9]{64}", v) for v in port["firmware"].values())):
      raise ValueError(f"Invalid experimental vehicle port in {manifest}")
    index["format"] = max(5 if system else 3, index["format"])
  if "starboard" in item:
    board = item["starboard"]
    if (type(board) is not dict or set(board) != {"version", "styles"} or type(board["version"]) is not int or board["version"] != 1 or
        type(board["styles"]) is not list or not 1 <= len(board["styles"]) <= 12 or
        len(json.dumps(board, separators=(",", ":")).encode()) > 32768):
      raise ValueError(f"Invalid StarBoard version, style count or size in {manifest}")
    names = {"Leave unchanged", "Match style"}
    for style in board["styles"]:
      if (type(style) is not dict or not style.keys() <= {"name", "palette", "roadColors", "widgetColors"} or
          type(style.get("name")) is not str or style["name"] in names or not 1 <= len(style["name"]) <= 32 or
          style["name"] != style["name"].strip() or not style["name"].isprintable() or type(style.get("palette")) is not dict or
          set(style["palette"]) != {"cardFill", "cardBorder", "text"} or
          any(type(v) is not str or not re.fullmatch("#[0-9A-Fa-f]{8}", v) for v in style["palette"].values())):
        raise ValueError(f"Invalid StarBoard name, fields or palette in {manifest}")
      names.add(style["name"])
    first = {k: v for k, v in board["styles"][0].items() if k != "name"}
    theme = manifest.parent / "files/theme.json"
    if theme.is_symlink() or not theme.is_file() or json.loads(theme.read_bytes()) != first:
      raise ValueError(f"Match files/theme.json to the first StarBoard style without its name in {manifest}")
  if "depends" in item or "conflicts" in item:
    index["format"] = max(4, index["format"])
    depends, conflicts = item.get("depends", {}), item.get("conflicts", [])
    if (type(depends) is not dict or type(conflicts) is not list or len(depends) + len(conflicts) > 24 or
        any(type(k) is not str or not re.fullmatch("[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}", k) or k == item["id"] for k in [*depends, *conflicts]) or
        any(type(v) is not str or len(v) > 48 or not re.fullmatch(r"(?:[0-9]+[.][0-9]+[.][0-9]+(?:-[A-Za-z0-9.-]+)?|[\^~][0-9]+[.][0-9]+[.][0-9]+)", v) for v in depends.values()) or
        len(set(conflicts)) != len(conflicts) or depends.keys() & set(conflicts)):
      raise ValueError(f"Invalid package dependencies or conflicts in {manifest}")
  item["files"] = []
  for path in sorted(files.rglob("*")):
    if path.is_symlink():
      raise ValueError(f"Symlinks are unsupported: {path}")
    if path.is_file():
      data = path.read_bytes()
      item["files"].append({"path": path.relative_to(files).as_posix(), "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
  if item.get("port", {}).get("extension"):
    for f in item["files"]:
      if f["path"].endswith(".py"):
        compile((files / f["path"]).read_bytes(), f["path"], "exec")
  if item.get("port", {}).get("hooks"):
    if {f["path"] for f in item["files"] if not f["path"].startswith(("pictures/", "extension/"))} != {"hooks.py"}:
      raise ValueError(f"Keep only hooks.py and optional pictures in {manifest}")
    compile((files / "hooks.py").read_bytes(), str(files / "hooks.py"), "exec")
  if item.get("port", {}).get("radar") and any(
      f["path"] != "radar.py" and not f["path"].startswith(("pictures/", "extension/")) and
      not re.fullmatch(r"radar/[a-zA-Z0-9_]+[.](py|dbc|json|csv|toml)", f["path"]) for f in item["files"]):
    raise ValueError(f"Keep radar helpers under files/radar/ in {manifest}")
  if "starboard" in item and {f["path"] for f in item["files"] if not f["path"].startswith("pictures/")} != {"theme.json"}:
    raise ValueError(f"Keep only theme.json and optional pictures with a StarBoard theme in {manifest}")
  formats[item["id"]] = max(index["format"], 12 if studio_features(item) else 1)
  index["modules"].append(item)
  return item.get("depends", {})


def collect(manifests, ids):
  available = {path.parent.name: path for path in manifests}
  pending = list(ids or available)
  seen = set()
  while pending:
    key = pending.pop()
    if key in seen:
      continue
    if key not in available:
      raise ValueError(f"Unknown module or missing dependency: {key}")
    seen.add(key)
    if len(seen) > 64:
      raise ValueError("Keep the catalog to 64 modules or fewer")
    dependencies = add_module(available[key])
    if ids:
      pending.extend(dependencies)
  index["modules"].sort(key=lambda item: item["id"])
  index["format"] = max(formats.values(), default=1)
  # Keep discovery metadata outside the pinned package, including on older clients.
  for item in index["modules"]:
    for field in ("categories", "discord", "issues"):
      if value := item.pop(field, None):
        index.setdefault(field, {})[item["id"]] = value

with tempfile.TemporaryDirectory(dir=None if args.emit or args.check else root) as tmp:
  temp = Path(tmp)
  draft = None
  try:
    manifests = list(root.glob("modules/*/module.json"))
    if args.system is not None:
      draft = system_module(args, temp)
      manifests.append(draft / "module.json")
    collect(manifests, [args.system] if args.draft else args.only)
    if args.featured:
      submitted = args.only or [item["id"] for item in index["modules"]]
      if any(key not in index.get("discord", {}) for key in submitted):
        check_featured(args.repo)
    raw = (json.dumps(editions(), indent=2, ensure_ascii=False) + "\n").encode()
    if not 1 <= len(index["modules"]) <= 64 or len(raw) > 256 * 1024:
      parser.error("Keep the catalog between 1 and 64 modules and at most 256 KiB")
    if args.starpilot:
      import contextlib
      with contextlib.redirect_stdout(sys.stderr if args.emit else sys.stdout):
        check_catalog(args.starpilot, index, draft)
  except ModuleNotFoundError as e:
    if e.name == "PIL":
      parser.error("This check needs Pillow (PIL). Activate the StarPilot Python environment and retry.")
    parser.error(str(e))
  except (ImportError, KeyError, OSError, SyntaxError, TypeError, ValueError, subprocess.SubprocessError) as e:
    parser.error(str(e))
  if args.emit:
    sys.stdout.buffer.write(raw)
  if args.check or args.emit:
    sys.exit(0)
  if not args.draft:
    with (temp / "zerog.json").open("wb") as output:
      output.write(raw)
      output.flush()
      os.fsync(output.fileno())
  if draft:
    destination = root / "modules" / draft.name
    destination.parent.mkdir(exist_ok=True)
    draft.rename(destination)
    if args.draft:
      print(f"Created modules/{destination.name}. Review module.json before rebuilding the catalog.")
      sys.exit(0)
  (temp / "zerog.json").replace(root / "zerog.json")
  if draft:
    print(f"Created modules/{draft.name} and updated zerog.json. Review the files and edit the details in module.json before publishing.")
