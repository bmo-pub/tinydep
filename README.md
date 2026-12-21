# tinydep

tinydep installs third-party code (archives, single files, repositories) into a `dep/` folder of
your project. You describe each package in a TOML manifest: the command that fetches it and the
paths to keep. tinydep runs the command, unpacks and copies the result, and installs it again
only when the description changes. It does not resolve dependencies.

tinydep is one Python file. It needs Python 3.11 or later and only the standard library.

## Quick start

1. Download `tinydep.py` from a [release](https://github.com/bmo-pub/tinydep/releases) and put it
   next to your build script.
2. Create `tinydep.toml`:

   ```toml
   [boost]
   fetch = "curl -fLO https://github.com/boostorg/boost/releases/download/boost-1.92.0/boost-1.92.0-b2-nodocs.tar.xz"
   unpack = true
   copy = { "/*/boost" = "/boost", "/*/LICENSE_1_0.txt" = "/LICENSE_1_0.txt" }
   probe = "boost/version.hpp"

   [rapidyaml]
   fetch = "curl -fLO https://github.com/biojppm/rapidyaml/releases/download/v0.16.0/rapidyaml.v0.16.0.singlehdr.hpp"
   sha256 = "0d0b8076174cf62f034406b03529fda542ebc9a17506d3bd6d949aedc4bfa6ab"
   copy = { "/*.hpp" = "/ryml_all.hpp" }
   probe = "ryml_all.hpp"
   ```

3. Run `python3 tinydep.py`. You get:

   ```
   dep/boost/boost/...
   dep/boost/LICENSE_1_0.txt
   dep/rapidyaml/ryml_all.hpp
   ```

   Run it again and both packages are up to date: tinydep fetches nothing.

To keep builds reproducible, commit `tinydep.py` to your repository, or let your build download it
from a fixed tag: `https://github.com/bmo-pub/tinydep/releases/download/<tag>/tinydep.py`.
(`releases/latest/download/tinydep.py` always gives the newest release.)

## Command line

```
python3 tinydep.py [-C DIR] [--force] [--dep-dir PATH] [--cache-dir PATH] [MANIFEST ...]
```

- By default, tinydep reads `tinydep.toml`, installs into `dep/` and keeps its cache in `.cache/`,
  all in the current folder. Where `tinydep.py` itself is does not matter.
- `-C DIR` makes paths relative to `DIR` instead of the current folder: the defaults, the
  manifests, `--dep-dir` and `--cache-dir`.
- `MANIFEST` is a path or a glob pattern. Put optional packages in separate manifests and install
  them on request: `tinydep.py tests.toml`, or all with `tinydep.py "*.toml"`. tinydep expands
  patterns itself, so they also work on Windows.
- `--force` also replaces folders that tinydep did not create; see
  [How tinydep decides](#how-tinydep-decides).
- When a manifest or a package fails, tinydep reports it, continues with the others and exits
  with code 1.

## Manifest

Each table describes one package. The table name is the package name and the name of its folder,
`dep/<name>`.

```toml
[barraquito]
fetch = "git clone --depth 1 --branch v0.1.0 https://github.com/bmo-pub/barraquito ."
probe = "build/SConstruct"
deploy = "scons -C build fetch"
redeploy = true

[UnrealEngine]
probe = "Engine/Config/BaseEngine.ini"
override = "BQ_UNREAL_ENGINE_ROOT"
```

| Field | Default | Meaning |
|---|---|---|
| `probe` | required | A file that every good install contains, relative to the package folder. |
| `fetch` | none | Shell command that fetches the package into the current folder, which is empty. Without `fetch`, you provide the package yourself and tinydep only checks that it is there. |
| `unpack` | `false` | The fetch result is one tar or zip archive; unpack it. tinydep detects the format from the content and writes only the files that `copy` can reach. |
| `copy` | `{ "/" = "/" }` | Maps source paths to destination paths, both starting with `/`. A folder copies its whole subtree; a file copies one file and can rename it. Only mapped paths are copied. In a source path, `*`, `?` and `[...]` match within one path segment and must match exactly one entry. |
| `skip` | `[".git", ".svn", ".hg"]` | Name patterns that are never copied, at any depth. Your list replaces the default; `[".*"]` skips all dot files and folders. |
| `sha256` | none | Expected hash of the fetch result, which must then be a single file. |
| `override` | none | Name of an environment variable that can point to your own copy of the package. |
| `deploy` | none | Command to run inside the package folder after a new install. If it fails, tinydep removes the folder. |
| `redeploy` | `false` | Also run `deploy` when the package is up to date. Use it for commands that are safe to repeat, such as a nested tinydep. |

`unpack`, `copy`, `sha256` and `deploy` need `fetch`; `redeploy` needs `deploy`. Unknown fields
are errors.

### Commands

tinydep runs `fetch` and `deploy` in the platform shell, `sh` or `cmd`. To support both, use
commands such as `curl` and `git`, joined with `&&`. To pin a git commit:
`git clone URL . && git checkout <sha>`.

Before it runs a command, tinydep replaces `$NAME` and `${NAME}` with the value of the environment
variable `NAME`. An unknown variable is an error; write `$$` for a literal `$`. `${PYTHON}` is
always the quoted path of the Python interpreter that runs tinydep.

## How tinydep decides

tinydep applies these rules to each package, in order:

1. **Override.** If the `override` variable is set and not empty, tinydep uses the folder it
   names and changes nothing. That folder must contain the probe.
2. **Your folder.** If `dep/<name>` exists without a `.tinydep` marker, it is yours. tinydep keeps
   it if it contains the probe and reports an error if not. With `--force`, tinydep replaces it.
3. **Up to date.** If the marker matches the recipe and the probe exists, the package is up to
   date. With `redeploy`, tinydep runs `deploy` again.
4. **Install.** Otherwise tinydep installs the package. It fetches it (or reuses the cached file),
   checks `sha256`, unpacks, copies and checks the probe, all in a staging folder. Then it
   replaces `dep/<name>`, runs `deploy` and writes the marker. A package without `fetch` that
   reaches this rule is reported as not found.

The **marker** records a hash of the **recipe**: the fields `fetch`, `unpack`, `copy`, `skip` and
`sha256`, before variable expansion. Change any of them and the next run installs the package
again. The other fields do not trigger a new install.

The **cache** keeps fetch results that are a single file, keyed by the `fetch` command. Packages
with the same `fetch` share one cached file, so their `sha256` values must not differ. Other
fetch results, such as a git clone, are fetched again on each install. You can delete the cache
at any time.

A package can install its own packages with a nested tinydep in `deploy`. They go into the
package's own `dep/`, so two packages can use different versions of a third one. To share one
copy, point its `override` variable at it.

## Use it from a build script

A build script can import `tinydep.py` to install packages or to find them without installing.

```python
import tinydep

project = tinydep.Project('build')    # like `tinydep.py -C build`
for package in project.load(['tinydep.toml']):
    package.install()
```

`Project` takes the same settings as the command line (`dep_dir`, `cache_dir`, `force`), and
`environ` replaces `os.environ` for override and command variables. `project.load` accepts
manifest paths and patterns. `project.add(name, table)` adds one package from a `dict` in
manifest form. Package names must be unique within a project, across all calls; loading the
same manifest again is fine.

To find a package, for example to get the folder that an `override` variable can change, call
`package.locate()`. It returns a `PackageFolder` with `path`, `managed` (tinydep installed the folder and
may replace it) and `stale` (the installed package does not match its recipe):

```python
try:
    folder = package.locate()
except tinydep.NotFoundError as missing:
    print(f'{missing}; run `scons fetch`')   # "lib: not found; provide dep/lib with lib.h ..."
else:
    use_include_dir(folder.path)
```

`install()` raises `NotFoundError` too, for a package without `fetch` that is not present. All
other failures raise `tinydep.Error`, and the message starts with the package name. Progress
messages go to the `tinydep` logger at level `INFO`.

The public names are those in `tinydep.__all__`; names that start with `_` are internal. The
docstrings are the full reference: `python3 -c "import tinydep; help(tinydep)"`.

## Safety

A manifest runs commands, so treat it like a build script. tinydep skips archive entries with
unsafe paths (absolute paths, `..` and drive letters), never creates or follows symlinks, and
builds each package in a staging folder before it replaces `dep/<name>`.

## Long paths on Windows

Windows limits paths to 260 characters unless long paths are enabled. A package with deep folders
can reach this limit in `dep/<name>` or in the staging folder in the cache. When a file operation
fails on such a path, the error message says so. To fix it, enable long paths in Windows
(`LongPathsEnabled`), use a shorter `--dep-dir`, `--cache-dir` or project folder, or narrow `copy`.

## Tests

```sh
python3 -m unittest tinydep_test -v
```
