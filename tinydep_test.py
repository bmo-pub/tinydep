import contextlib
import io
import io as _io
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
import unittest.mock
import zipfile
from pathlib import Path

import tinydep

COPIER = '''\
import os, shutil, sys
from pathlib import Path
base = Path(os.environ['FIXTURES'])
with open(base.parent / 'fetch.log', 'a') as log:
    log.write(' '.join(sys.argv[1:]) + '\\n')
for name in sys.argv[1:]:
    if name == 'FAIL':
        open('partial', 'w').close()
        sys.exit(3)
    source = base / name
    if source.is_dir():
        shutil.copytree(source, Path.cwd(), symlinks=True, dirs_exist_ok=True)
    else:
        shutil.copy(source, Path.cwd())
'''


class TinydepTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(tinydep._remove_tree, self.tmp)
        self.src = self.tmp / 'src'
        self.src.mkdir()
        self.dep = self.tmp / 'dep'
        self.cache = self.tmp / 'cache'
        copier = self.tmp / 'copier.py'
        copier.write_text(COPIER, encoding='utf-8')
        self.environ = {
            **os.environ,
            'COPY': f'{tinydep._quote(sys.executable)} {tinydep._quote(str(copier))}',
            'FIXTURES': str(self.src),
        }

    def write_manifest(self, text, name='tinydep.toml'):
        path = self.tmp / name
        path.write_text(text, encoding='utf-8')
        return path

    def run_tinydep(self, *args, manifests=None, environ=None):
        if manifests is None:
            manifests = [str(self.tmp / 'tinydep.toml')]
        argv = ['--dep-dir', str(self.dep), '--cache-dir', str(self.cache), *args, *manifests]
        out, err = io.StringIO(), io.StringIO()
        with (unittest.mock.patch.dict(os.environ, self.environ if environ is None else environ, clear=True),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            code = tinydep.main(argv)
        return code, out.getvalue(), err.getvalue()

    def assert_ok(self, *args, **kwargs):
        code, out, err = self.run_tinydep(*args, **kwargs)
        self.assertEqual(code, 0, err)
        return out

    def assert_fails(self, expected, *args, **kwargs):
        code, out, err = self.run_tinydep(*args, **kwargs)
        self.assertEqual(code, 1, out)
        self.assertIn(expected, err)
        return err

    def fetch_count(self):
        log = self.tmp / 'fetch.log'
        return len(log.read_text().splitlines()) if log.exists() else 0

    def make_file(self, name, content=b'data'):
        path = self.src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def make_tar(self, name, files, mode='w:gz', extra=None):
        path = self.src / name
        with tarfile.open(path, mode) as tar:
            for member_name, content in files.items():
                info = tarfile.TarInfo(member_name)
                info.size = len(content)
                tar.addfile(info, _io.BytesIO(content))
            if extra:
                extra(tar)
        return path

    def make_zip(self, name, files):
        path = self.src / name
        with zipfile.ZipFile(path, 'w') as archive:
            for member_name, content in files.items():
                archive.writestr(member_name, content)
        return path


LIB = {'lib-1.0/include/lib.h': b'h', 'lib-1.0/src/lib.c': b'c', 'lib-1.0/LICENSE': b'l'}


class ManifestTest(TinydepTestCase):
    def load(self, text):
        return tinydep.Project(self.tmp).load([self.write_manifest(text)])

    def test_full_entry(self):
        [package] = self.load('''
[lib]
fetch = "curl -fLO https://example.com/lib.tar.gz"
unpack = true
copy = { "/*/include" = "/include", "/*/LICENSE" = "/LICENSE" }
skip = [".*"]
sha256 = "%s"
probe = "include/lib.h"
override = "LIB_ROOT"
deploy = "${PYTHON} build/tinydep.py"
redeploy = true
''' % ('AB' * 32))
        self.assertEqual(package.name, 'lib')
        self.assertTrue(package.unpack)
        self.assertEqual(package.copy, (('/*/include', '/include'), ('/*/LICENSE', '/LICENSE')))
        self.assertEqual(package.skip, ('.*',))
        self.assertEqual(package.sha256, 'ab' * 32)
        self.assertEqual(package.override, 'LIB_ROOT')
        self.assertTrue(package.redeploy)

    def test_defaults(self):
        [package] = self.load('[lib]\nfetch = "x"\nprobe = "a"\n')
        self.assertEqual(package.copy, (('/', '/'),))
        self.assertEqual(package.skip, ('.git', '.svn', '.hg'))
        self.assertFalse(package.unpack)
        self.assertIsNone(package.sha256)

    def test_errors(self):
        cases = {
            'name = 1\n': 'must be a table',
            '[".x"]\nprobe = "a"\n': 'one path segment',
            '[lib]\nfetch = "x"\n': '"probe" is required',
            '[lib]\nprobe = "a"\nfetch = "x"\nurl = "y"\n': 'unknown field "url"',
            '[lib]\nprobe = "a"\nfetch = "x"\nunpack = "yes"\n': '"unpack" must be a bool',
            '[lib]\nprobe = "a"\nfetch = "x"\nsha256 = "12"\n': '64 hex digits',
            '[lib]\nprobe = "a"\nfetch = "x"\ncopy = { "a" = "/b" }\n': 'must start with "/"',
            '[lib]\nprobe = "a"\nfetch = "x"\ncopy = { "/../a" = "/b" }\n': 'must start with "/"',
            '[lib]\nprobe = "a"\nfetch = "x"\ncopy = { "/a" = 1 }\n': 'values must be strings',
            '[lib]\nprobe = "a"\nfetch = "x"\nskip = [1]\n': 'list of non-empty strings',
            '[lib]\nprobe = "/a"\nfetch = "x"\n': '"probe" must be a relative path',
            '[lib]\nprobe = "../a"\nfetch = "x"\n': '"probe" must be a relative path',
            '[lib]\nprobe = "a"\nunpack = true\n': '"unpack" needs "fetch"',
            '[lib]\nprobe = "a"\ndeploy = "x"\n': '"deploy" needs "fetch"',
            '[lib]\nprobe = "a"\nfetch = "x"\nredeploy = true\n': '"redeploy" needs "deploy"',
            '[lib\n': 'invalid TOML',
        }
        for text, message in cases.items():
            with self.subTest(text=text):
                with self.assertRaises(tinydep.Error) as caught:
                    self.load(text)
                self.assertIn(message, str(caught.exception))

    def test_missing_file(self):
        with self.assertRaisesRegex(tinydep.Error, 'cannot read'):
            tinydep.Project(self.tmp).load(['missing.toml'])

    def test_manifest_is_recorded(self):
        project = tinydep.Project(self.tmp)
        path = self.write_manifest('[lib]\nfetch = "x"\nprobe = "a"\n')
        [package] = project.load([path])
        self.assertEqual(package.manifest, path)
        self.assertIsNone(project.add('other', {'probe': 'a'}).manifest)

    def test_add_validates_like_a_manifest(self):
        with self.assertRaisesRegex(tinydep.Error, '^lib: "probe" is required$'):
            tinydep.Project(self.tmp).add('lib', {'fetch': 'x'})
        with self.assertRaisesRegex(tinydep.Error, '^lib: must be a table$'):
            tinydep.Project(self.tmp).add('lib', 'x')


class ExpandTest(unittest.TestCase):
    def test_variables(self):
        self.assertEqual(tinydep._Shell({'A': 'v'}, 'py').expand('$A ${A}x $$A'), 'v vx $A')

    def test_python_is_quoted(self):
        python = '/a b/python' if os.name != 'nt' else r'C:\Program Files\python.exe'
        expanded = tinydep._Shell({}, python).expand('${PYTHON} x.py')
        self.assertEqual(expanded, tinydep._quote(python) + ' x.py')
        self.assertNotEqual(expanded, python + ' x.py')

    def test_python_overrides_environment(self):
        self.assertEqual(tinydep._Shell({'PYTHON': 'other'}, 'py').expand('$PYTHON'), 'py')

    def test_unknown_variable(self):
        with self.assertRaisesRegex(tinydep.Error, r'unknown variable \$MISSING'):
            tinydep._Shell({}, 'py').expand('${MISSING}')

    def test_lone_dollar(self):
        with self.assertRaisesRegex(tinydep.Error, 'invalid "\\$"'):
            tinydep._Shell({}, 'py').expand('a $ b')


class FetchTest(TinydepTestCase):
    def test_single_file_is_kept(self):
        self.make_file('lib.jar', b'PK-not-unpacked')
        self.write_manifest('[lib]\nfetch = "$COPY lib.jar"\nprobe = "lib.jar"\n')
        self.assert_ok()
        self.assertEqual((self.dep / 'lib' / 'lib.jar').read_bytes(), b'PK-not-unpacked')
        self.assertRegex((self.dep / 'lib' / '.tinydep').read_text(), '^[0-9a-f]{64}\n$')

    def test_archive_formats(self):
        for name, maker in {
            'lib.tar.gz': lambda n: self.make_tar(n, LIB, 'w:gz'),
            'lib.tar.xz': lambda n: self.make_tar(n, LIB, 'w:xz'),
            'lib.tar': lambda n: self.make_tar(n, LIB, 'w'),
            'lib.zip': lambda n: self.make_zip(n, LIB),
            'lib.bin': lambda n: self.make_zip(n, LIB),
        }.items():
            with self.subTest(name=name):
                maker(name)
                package = name.replace('.', '_')
                self.write_manifest(f'[{package}]\nfetch = "$COPY {name}"\nunpack = true\n'
                                    'copy = { "/*" = "/" }\nprobe = "include/lib.h"\n')
                self.assert_ok()
                self.assertEqual((self.dep / package / 'src' / 'lib.c').read_bytes(), b'c')

    def test_damaged_archive(self):
        archive = self.make_tar('lib.tar.gz', LIB)
        archive.write_bytes(archive.read_bytes()[:-40])
        self.write_manifest('[lib]\nfetch = "$COPY lib.tar.gz"\nunpack = true\nprobe = "a"\n')
        self.assert_fails('lib: cannot unpack lib.tar.gz')
        self.assertFalse((self.dep / 'lib').exists())

    def test_unpack_of_non_archive(self):
        self.make_file('lib.txt', b'text')
        self.write_manifest('[lib]\nfetch = "$COPY lib.txt"\nunpack = true\nprobe = "a"\n')
        self.assert_fails('not a tar or zip archive')
        self.assertFalse((self.dep / 'lib').exists())

    def test_tree_with_unpack_or_sha256(self):
        self.make_file('tree/a.txt')
        self.make_file('tree/b.txt')
        for field in ('unpack = true', f'sha256 = "{"0" * 64}"'):
            with self.subTest(field=field):
                self.write_manifest(f'[lib]\nfetch = "$COPY tree"\n{field}\nprobe = "a.txt"\n')
                self.assert_fails('need a fetch result of exactly one file')

    def test_sha256(self):
        archive = self.make_tar('lib.tar.gz', LIB)
        good = tinydep._hash_file(archive)
        self.write_manifest(f'[lib]\nfetch = "$COPY lib.tar.gz"\nunpack = true\nsha256 = "{"0" * 64}"\n'
                            'probe = "lib-1.0/LICENSE"\n')
        self.assert_fails('sha256 mismatch')
        self.assertFalse((self.dep / 'lib').exists())
        self.assertFalse((self.cache / 'files').exists() and any((self.cache / 'files').iterdir()))
        self.write_manifest(f'[lib]\nfetch = "$COPY lib.tar.gz"\nunpack = true\nsha256 = "{good}"\n'
                            'probe = "lib-1.0/LICENSE"\n')
        self.assert_ok()

    def test_cache_is_reused(self):
        self.make_tar('lib.tar.gz', LIB)
        self.write_manifest('[lib]\nfetch = "$COPY lib.tar.gz"\nunpack = true\nprobe = "lib-1.0/LICENSE"\n')
        self.assert_ok()
        self.write_manifest('[lib]\nfetch = "$COPY lib.tar.gz"\nunpack = true\n'
                            'copy = { "/*/include" = "/" }\nprobe = "lib.h"\n')
        self.assert_ok()
        self.assertEqual(self.fetch_count(), 1)
        self.assertFalse((self.dep / 'lib' / 'LICENSE').exists())
        tinydep._remove_tree(self.dep)
        self.assert_ok()
        self.assertEqual(self.fetch_count(), 1)

    def test_stale_cache_is_fetched_again(self):
        archive = self.make_tar('lib.tar.gz', LIB)
        self.write_manifest('[lib]\nfetch = "$COPY lib.tar.gz"\nunpack = true\nprobe = "lib-1.0/LICENSE"\n')
        self.assert_ok()
        self.make_tar('lib.tar.gz', {**LIB, 'lib-1.0/NEW': b'n'})
        self.write_manifest(f'[lib]\nfetch = "$COPY lib.tar.gz"\nunpack = true\n'
                            f'sha256 = "{tinydep._hash_file(archive)}"\nprobe = "lib-1.0/NEW"\n')
        self.assert_ok()
        self.assertEqual(self.fetch_count(), 2)

    def test_unsafe_members_are_skipped(self):
        def add_unsafe(tar):
            for name in ('../evil', '/abs', 'c:/drive'):
                info = tarfile.TarInfo(name)
                info.size = 1
                tar.addfile(info, _io.BytesIO(b'x'))
            link = tarfile.TarInfo('link')
            link.type = tarfile.SYMTYPE
            link.linkname = '/etc/passwd'
            tar.addfile(link)
        self.make_tar('lib.tar.gz', {'ok': b'1'}, extra=add_unsafe)
        self.write_manifest('[lib]\nfetch = "$COPY lib.tar.gz"\nunpack = true\nprobe = "ok"\n')
        self.assert_ok()
        self.assertEqual(sorted(p.name for p in (self.dep / 'lib').iterdir()), ['.tinydep', 'ok'])
        self.assertFalse((self.tmp / 'evil').exists())

    def test_zip_symlink_is_skipped(self):
        path = self.src / 'lib.zip'
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('ok', b'1')
            link = zipfile.ZipInfo('link')
            link.external_attr = (0o120777 << 16)
            archive.writestr(link, b'/etc/passwd')
        self.write_manifest('[lib]\nfetch = "$COPY lib.zip"\nunpack = true\nprobe = "ok"\n')
        self.assert_ok()
        self.assertFalse((self.dep / 'lib' / 'link').exists())

    def unpacked_files(self, archive, copy):
        dest = self.tmp / 'unpacked'
        tinydep._remove_tree(dest)
        dest.mkdir()
        tinydep._unpack(archive, dest, tinydep._Copier(copy, tinydep._DEFAULT_SKIP))
        return sorted(p.relative_to(dest).as_posix() + ('/' if p.is_dir() else '') for p in dest.rglob('*'))

    def test_unpack_writes_only_what_copy_reaches(self):
        archive = self.make_tar('lib.tar.gz', {**LIB, 'lib-1.0/src/deep/x.c': b'x', 'other/include/o.h': b'o'})
        self.assertEqual(self.unpacked_files(archive, [('/*/include', '/'), ('/lib-1.0/LICENSE', '/L')]),
                         ['lib-1.0/', 'lib-1.0/LICENSE', 'lib-1.0/include/', 'lib-1.0/include/lib.h',
                          'other/', 'other/include/', 'other/include/o.h'])
        self.assertEqual(self.unpacked_files(archive, [('/lib-1.0/src/*.c', '/')]),
                         ['lib-1.0/', 'lib-1.0/src/', 'lib-1.0/src/lib.c'])
        self.assertEqual(len(self.unpacked_files(archive, tinydep._DEFAULT_COPY)), 11)

    def test_partial_unpack_keeps_wildcard_errors(self):
        self.make_tar('lib.tar.gz', {**LIB, 'lib-2.0/src/lib.c': b'c'})
        self.write_manifest('[lib]\nfetch = "$COPY lib.tar.gz"\nunpack = true\n'
                            'copy = { "/*/include" = "/" }\nprobe = "lib.h"\n')
        self.assert_fails('"*" must match exactly one entry, found lib-1.0, lib-2.0')

    def test_long_path_hint(self):
        long_path = 'C:\\' + 'x' * 300
        with unittest.mock.patch.object(tinydep, '_PATH_LIMIT', 260):
            with self.assertRaisesRegex(tinydep.Error, 'lib: .*303 characters.*Windows limit of 260'):
                with tinydep._named('lib'):
                    raise FileNotFoundError(2, 'No such file or directory', long_path)
            with self.assertRaises(tinydep.Error) as short:
                with tinydep._named('lib'):
                    raise FileNotFoundError(2, 'No such file or directory', 'C:\\short')
            self.assertNotIn('Windows', str(short.exception))
        with self.assertRaises(tinydep.Error) as other_os:
            with tinydep._named('lib'):
                raise FileNotFoundError(2, 'No such file or directory', long_path)
        self.assertNotIn('Windows', str(other_os.exception))

    def test_failing_fetch(self):
        self.write_manifest('[lib]\nfetch = "$COPY FAIL"\nprobe = "a"\n')
        self.assert_fails('fetch failed with exit code 3')
        self.assertFalse((self.dep / 'lib').exists())
        self.assertFalse((self.cache / 'stage' / 'lib').exists())

    def test_unknown_variable_in_fetch(self):
        self.write_manifest('[lib]\nfetch = "$NOT_SET_ANYWHERE x"\nprobe = "a"\n')
        environ = {k: v for k, v in self.environ.items() if k != 'NOT_SET_ANYWHERE'}
        self.assert_fails('unknown variable $NOT_SET_ANYWHERE', environ=environ)


class CopyTest(TinydepTestCase):
    def install(self, copy, skip=None, probe='x'):
        skip_line = f'skip = {skip}\n' if skip is not None else ''
        self.write_manifest(f'[lib]\nfetch = "$COPY tree"\ncopy = {copy}\n{skip_line}probe = "{probe}"\n')
        return self.run_tinydep()

    def setUp(self):
        super().setUp()
        for name in ('lib-1.0/include/a.h', 'lib-1.0/include/sub/b.h', 'lib-1.0/single.hpp',
                     'lib-1.0/.github/ci.yml', 'lib-1.0/.clang-format', '.git/HEAD', 'top.txt'):
            self.make_file(f'tree/{name}')

    def files(self):
        root = self.dep / 'lib'
        return sorted(p.relative_to(root).as_posix() for p in root.rglob('*')
                      if p.is_file() and p.name != '.tinydep')

    def test_default_copies_everything_but_vcs(self):
        code, _, err = self.install('{ "/" = "/" }', probe='top.txt')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.files(), ['lib-1.0/.clang-format', 'lib-1.0/.github/ci.yml',
                                        'lib-1.0/include/a.h', 'lib-1.0/include/sub/b.h',
                                        'lib-1.0/single.hpp', 'top.txt'])

    def test_folder_file_and_rename(self):
        code, _, err = self.install('{ "/lib-*/include" = "/inc", "/*/single.hpp" = "/x.hpp" }', probe='x.hpp')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.files(), ['inc/a.h', 'inc/sub/b.h', 'x.hpp'])

    def test_skip_dot_entries(self):
        code, _, err = self.install('{ "/" = "/" }', skip='[".*"]', probe='top.txt')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.files(), ['lib-1.0/include/a.h', 'lib-1.0/include/sub/b.h',
                                        'lib-1.0/single.hpp', 'top.txt'])

    def test_empty_skip(self):
        code, _, err = self.install('{ "/" = "/" }', skip='[]', probe='.git/HEAD')
        self.assertEqual(code, 0, err)
        self.assertIn('.git/HEAD', self.files())

    def test_wildcard_must_match_one(self):
        self.make_file('tree/lib-2.0/x')
        code, _, err = self.install('{ "/lib-*" = "/" }')
        self.assertEqual(code, 1)
        self.assertIn('must match exactly one entry, found lib-1.0, lib-2.0', err)
        code, _, err = self.install('{ "/nothing-*" = "/" }')
        self.assertIn('found nothing', err)

    def test_missing_source(self):
        code, _, err = self.install('{ "/lib-1.0/missing" = "/" }')
        self.assertEqual(code, 1)
        self.assertIn('lib: "copy" source "/lib-1.0/missing" matches nothing', err)

    def test_collision(self):
        code, _, err = self.install('{ "/lib-*/include" = "/", "/lib-*/include/a.h" = "/a.h" }', probe='a.h')
        self.assertEqual(code, 1)
        self.assertIn('two "copy" entries write /a.h', err)

    def test_file_to_root(self):
        code, _, err = self.install('{ "/top.txt" = "/" }')
        self.assertEqual(code, 1)
        self.assertIn('needs a file name', err)

    @unittest.skipIf(os.name == 'nt', 'symlinks need privileges on Windows')
    def test_symlinks_in_tree_are_not_copied(self):
        os.symlink('/etc', self.src / 'tree' / 'etc-link')
        os.symlink('/etc/hostname', self.src / 'tree' / 'file-link')
        code, _, err = self.install('{ "/" = "/" }', probe='top.txt')
        self.assertEqual(code, 0, err)
        self.assertFalse(any('link' in name for name in self.files()))


class RulesTest(TinydepTestCase):
    def setUp(self):
        super().setUp()
        self.make_file('lib.h', b'v1')
        self.write_manifest('[lib]\nfetch = "$COPY lib.h"\nprobe = "lib.h"\noverride = "LIB_ROOT"\n')

    def test_second_run_fetches_nothing(self):
        self.assert_ok()
        out = self.assert_ok()
        self.assertIn('lib: up to date', out)
        self.assertEqual(self.fetch_count(), 1)

    def test_recipe_change_reinstalls(self):
        self.assert_ok()
        self.make_file('lib2.h', b'v2')
        self.write_manifest('[lib]\nfetch = "$COPY lib2.h"\ncopy = { "/lib2.h" = "/lib.h" }\nprobe = "lib.h"\n')
        self.assert_ok()
        self.assertEqual((self.dep / 'lib' / 'lib.h').read_bytes(), b'v2')

    def test_user_folder(self):
        self.make_file('../dep/lib/lib.h', b'mine')
        out = self.assert_ok()
        self.assertIn('using your folder', out)
        self.assertEqual((self.dep / 'lib' / 'lib.h').read_bytes(), b'mine')
        self.assertEqual(self.fetch_count(), 0)
        self.assert_ok('--force')
        self.assertEqual((self.dep / 'lib' / 'lib.h').read_bytes(), b'v1')

    def test_user_folder_without_probe(self):
        (self.dep / 'lib').mkdir(parents=True)
        self.assert_fails('has no .tinydep marker and no lib.h')
        self.assert_ok('--force')

    def test_override(self):
        root = self.tmp / 'mine'
        root.mkdir()
        (root / 'lib.h').write_text('x')
        out = self.assert_ok(environ={**self.environ, 'LIB_ROOT': str(root)})
        self.assertIn(f'using {root} from LIB_ROOT', out)
        self.assertFalse(self.dep.exists())
        self.assert_ok(environ={**self.environ, 'LIB_ROOT': ''})
        self.assertTrue((self.dep / 'lib' / 'lib.h').exists())

    def test_override_without_probe(self):
        self.assert_fails('does not contain lib.h', environ={**self.environ, 'LIB_ROOT': str(self.tmp)})
        self.assertFalse(self.dep.exists())

    def test_entry_without_fetch(self):
        self.write_manifest('[manual]\nprobe = "a.ini"\noverride = "MANUAL_ROOT"\n')
        self.assert_fails('manual: not found; provide')
        self.make_file('../dep/manual/a.ini')
        self.assertIn('using your folder', self.assert_ok())

    def test_read_only_file_in_replaced_folder(self):
        self.assert_ok()
        read_only = self.dep / 'lib' / 'lib.h'
        os.chmod(read_only, stat.S_IREAD)
        self.make_file('lib2.h', b'v2')
        self.write_manifest('[lib]\nfetch = "$COPY lib2.h"\ncopy = { "/lib2.h" = "/lib.h" }\nprobe = "lib.h"\n')
        self.assert_ok()
        self.assertEqual((self.dep / 'lib' / 'lib.h').read_bytes(), b'v2')


class LocateTest(TinydepTestCase):
    TABLE = {'probe': 'lib.h', 'fetch': '$COPY lib.h', 'override': 'LIB_ROOT'}

    def locate(self, table=TABLE, environ=None):
        project = tinydep.Project(self.tmp, dep_dir=self.dep, cache_dir=self.cache,
                                  environ=self.environ if environ is None else environ)
        return project.add('lib', table).locate()

    def install_lib(self):
        self.make_file('lib.h')
        self.write_manifest('[lib]\nfetch = "$COPY lib.h"\nprobe = "lib.h"\noverride = "LIB_ROOT"\n')
        self.assert_ok()

    def test_missing_package(self):
        with self.assertRaises(tinydep.NotFoundError) as raised:
            self.locate()
        self.assertEqual(str(raised.exception),
                         f'lib: not found; provide {self.dep / "lib"} with lib.h or set LIB_ROOT')

    def test_override(self):
        root = self.tmp / 'mine'
        (root / 'lib.h').parent.mkdir()
        (root / 'lib.h').write_text('x')
        (self.dep / 'lib').mkdir(parents=True)
        found = self.locate(environ={**self.environ, 'LIB_ROOT': str(root)})
        self.assertEqual(found, tinydep.PackageFolder(root, managed=False))

    def test_override_without_probe(self):
        with self.assertRaisesRegex(tinydep.Error, re.escape(f'lib: LIB_ROOT={self.tmp} does not contain lib.h')):
            self.locate(environ={**self.environ, 'LIB_ROOT': str(self.tmp)})

    def test_empty_override_is_ignored(self):
        with self.assertRaises(tinydep.NotFoundError):
            self.locate(environ={**self.environ, 'LIB_ROOT': ''})

    def test_user_folder(self):
        self.make_file('../dep/lib/lib.h', b'mine')
        self.assertEqual(self.locate(), tinydep.PackageFolder(self.dep / 'lib', managed=False))

    def test_unmarked_folder_without_probe(self):
        (self.dep / 'lib').mkdir(parents=True)
        with self.assertRaisesRegex(tinydep.Error, 'lib: .* has no .tinydep marker and no lib.h') as raised:
            self.locate()
        self.assertNotIsInstance(raised.exception, tinydep.NotFoundError)

    def test_managed_folder_current(self):
        self.install_lib()
        self.assertEqual(self.locate(), tinydep.PackageFolder(self.dep / 'lib', managed=True))

    def test_recipe_decides_stale(self):
        self.install_lib()
        base = {'probe': 'lib.h', 'fetch': '$COPY lib.h'}
        same = [{**base, 'override': 'UNSET_VARIABLE', 'deploy': 'd', 'redeploy': True}]
        different = [{**base, 'fetch': '$COPY lib2.h'}, {**base, 'unpack': True}, {**base, 'copy': {'/x': '/'}},
                     {**base, 'skip': []}, {**base, 'sha256': '0' * 64}]
        for table in same:
            self.assertFalse(self.locate(table).stale, table)
        for table in different:
            self.assertEqual(self.locate(table), tinydep.PackageFolder(self.dep / 'lib', managed=True, stale=True))

    def test_managed_folder_without_probe(self):
        self.install_lib()
        (self.dep / 'lib' / 'lib.h').unlink()
        self.assertEqual(self.locate(), tinydep.PackageFolder(self.dep / 'lib', managed=True, stale=True))
        self.assert_ok()
        self.assertTrue((self.dep / 'lib' / 'lib.h').exists())

    def test_defaults_to_os_environ_and_accepts_str(self):
        root = self.tmp / 'mine'
        root.mkdir()
        (root / 'lib.h').write_text('x')
        with unittest.mock.patch.dict(os.environ, {'LIB_ROOT': str(root)}):
            found = tinydep.Project(str(self.tmp), dep_dir=str(self.dep)).add('lib', self.TABLE).locate()
        self.assertEqual(found, tinydep.PackageFolder(root, managed=False))


class LoadTest(TinydepTestCase):
    def setUp(self):
        super().setUp()
        self.project = tinydep.Project(self.tmp)

    def test_packages_with_their_manifest(self):
        one = self.write_manifest('[a]\nprobe = "a.h"\n[b]\nprobe = "b.h"\n', 'one.toml')
        two = self.write_manifest('[c]\nprobe = "c.h"\n', 'two.toml')
        loaded = self.project.load([one, two])
        self.assertEqual([(package.manifest, package.name) for package in loaded],
                         [(one, 'a'), (one, 'b'), (two, 'c')])

    def test_paths_and_patterns_relative_to_root(self):
        one = self.write_manifest('[a]\nprobe = "a.h"\n', 'one.toml')
        self.write_manifest('[b]\nprobe = "b.h"\n', 'two.toml')
        self.assertEqual([package.name for package in self.project.load('one.toml')], ['a'])
        self.assertEqual([package.name for package in self.project.load(['*.toml'])], ['a', 'b'])
        self.assertEqual(self.project.load([one])[0].manifest, one)

    def test_default_manifest(self):
        path = self.write_manifest('[a]\nprobe = "a.h"\n')
        self.assertEqual([package.manifest for package in self.project.load()], [path])

    def test_loading_again_gives_same_packages(self):
        one = self.write_manifest('[a]\nprobe = "a.h"\n', 'one.toml')
        first = self.project.load([one])
        again = self.project.load([one, one])
        self.assertEqual(len(again), 1)
        self.assertIs(again[0], first[0])

    def test_duplicate_name_across_manifests(self):
        one = self.write_manifest('[a]\nprobe = "a.h"\n', 'one.toml')
        two = self.write_manifest('[a]\nprobe = "other.h"\n', 'two.toml')
        with self.assertRaises(tinydep.Error) as raised:
            self.project.load([one, two])
        self.assertEqual(str(raised.exception), f'{two}: a: already defined in {one}')

    def test_duplicate_name_across_calls(self):
        one = self.write_manifest('[a]\nprobe = "a.h"\n', 'one.toml')
        two = self.write_manifest('[a]\nprobe = "a.h"\n', 'two.toml')
        self.project.load([one])
        with self.assertRaisesRegex(tinydep.Error, f'^{re.escape(str(two))}: a: already defined in'):
            self.project.load([two])
        with self.assertRaisesRegex(tinydep.Error, f'^a: already defined in {re.escape(str(one))}$'):
            self.project.add('a', {'probe': 'a.h'})
        added = self.project.add('b', {'probe': 'b.h'})
        self.assertIs(self.project.add('b', {'probe': 'b.h'}), added)

    def test_on_error_collects_and_continues(self):
        bad = self.write_manifest('[x\n', 'bad.toml')
        one = self.write_manifest('[a]\nprobe = "a.h"\n', 'one.toml')
        two = self.write_manifest('[a]\nprobe = "b.h"\n[c]\nprobe = "c.h"\n', 'two.toml')
        errors = []
        loaded = self.project.load([bad, one, two], on_error=errors.append)
        self.assertEqual([(package.manifest, package.name) for package in loaded], [(one, 'a'), (two, 'c')])
        self.assertEqual(len(errors), 2)
        self.assertIn('invalid TOML', str(errors[0]))
        self.assertIn('already defined', str(errors[1]))

    def test_pattern_without_match(self):
        errors = []
        self.assertEqual(self.project.load(['*.none'], on_error=errors.append), [])
        self.assertEqual([str(error) for error in errors], ['no manifest matches "*.none"'])

    def test_same_fetch_with_other_sha256(self):
        first, second = '1' * 64, '2' * 64
        one = self.write_manifest(f'[a]\nfetch = "get x"\nsha256 = "{first}"\nprobe = "a.h"\n', 'one.toml')
        two = self.write_manifest(f'[b]\nfetch = "get x"\nsha256 = "{second}"\nprobe = "b.h"\n'
                                  f'[c]\nfetch = "get x"\nsha256 = "{first}"\nprobe = "c.h"\n'
                                  '[d]\nfetch = "get x"\nprobe = "d.h"\n', 'two.toml')
        errors = []
        loaded = self.project.load([one, two], on_error=errors.append)
        self.assertEqual([package.name for package in loaded], ['a', 'c', 'd'])
        self.assertEqual([str(error) for error in errors],
                         [f'{two}: b: "sha256" differs from a in {one}, which has the same "fetch"'])
        with self.assertRaisesRegex(tinydep.Error, 'b: "sha256" differs from a'):
            tinydep.Project(self.tmp).load([one, two])
        with self.assertRaisesRegex(tinydep.Error, '^e: "sha256" differs from a'):
            self.project.add('e', {'probe': 'e.h', 'fetch': 'get x', 'sha256': second})

    def test_invalid_manifest(self):
        bad = self.write_manifest('[x\n', 'bad.toml')
        with self.assertRaisesRegex(tinydep.Error, 'bad.toml: invalid TOML'):
            self.project.load([bad])


class PackageTest(TinydepTestCase):
    TABLE = {'probe': 'lib.h', 'fetch': '$COPY lib.h', 'override': 'LIB_ROOT'}

    def setUp(self):
        super().setUp()
        self.make_file('lib.h', b'v1')
        self.project = self.make_project()

    def make_project(self, **options):
        return tinydep.Project(self.tmp, dep_dir=self.dep, cache_dir=self.cache, environ=self.environ, **options)

    def test_install_returns_package_folder_and_logs(self):
        package = self.project.add('lib', self.TABLE)
        with self.assertLogs('tinydep', 'INFO') as logs:
            found = package.install()
            self.assertEqual(found, tinydep.PackageFolder(self.dep / 'lib', managed=True))
            self.assertEqual(package.install(), found)
        self.assertEqual([record.getMessage() for record in logs.records],
                         [f'lib: installed in {self.dep / "lib"}', 'lib: up to date'])
        self.assertEqual(package.locate(), found)
        self.assertEqual(self.fetch_count(), 1)

    def test_environ_is_not_os_environ(self):
        self.assertNotIn('COPY', os.environ)
        self.project.add('lib', self.TABLE).install()
        self.assertTrue((self.dep / 'lib' / 'lib.h').exists())

    def test_failure_names_package(self):
        package = self.project.add('bad', {'probe': 'x', 'fetch': '$COPY FAIL'})
        with self.assertRaisesRegex(tinydep.Error, '^bad: fetch failed with exit code 3'):
            package.install()

    def test_not_found(self):
        manual = self.project.add('manual', {'probe': 'a.ini'})
        for method in (manual.locate, manual.install):
            with self.subTest(method=method.__name__):
                with self.assertRaises(tinydep.NotFoundError) as raised:
                    method()
                self.assertEqual(str(raised.exception),
                                 f'manual: not found; provide {self.dep / "manual"} with a.ini')

    def test_force(self):
        self.make_file('../dep/lib/lib.h', b'mine')
        self.assertFalse(self.project.add('lib', self.TABLE).install().managed)
        forced = self.make_project(force=True).add('lib', self.TABLE)
        self.assertTrue(forced.install().managed)
        self.assertEqual((self.dep / 'lib' / 'lib.h').read_bytes(), b'v1')


class PublicApiTest(unittest.TestCase):
    def test_public_names(self):
        public = {name for name, value in vars(tinydep).items()
                  if not name.startswith('_') and getattr(value, '__module__', None) == 'tinydep'}
        self.assertEqual(public, {'main', 'PackageFolder', 'Project', 'Package', 'Error', 'NotFoundError'})


DEPLOY_SCRIPT = '''\
import sys
from pathlib import Path
with open(Path(__file__).parent.parent / 'deploy.log', 'a') as log:
    log.write('deploy\\n')
sys.exit(int(Path('status').read_text()) if Path('status').exists() else 0)
'''


class DeployTest(TinydepTestCase):
    def setUp(self):
        super().setUp()
        self.make_file('pkg/deploy.py', DEPLOY_SCRIPT.encode())
        self.make_file('pkg/probe')

    def manifest(self, redeploy=False):
        self.write_manifest('[pkg]\nfetch = "$COPY pkg"\nprobe = "probe"\ndeploy = "${PYTHON} deploy.py"\n'
                            + ('redeploy = true\n' if redeploy else ''))

    def deploy_count(self):
        log = self.dep / 'deploy.log'
        return len(log.read_text().splitlines()) if log.exists() else 0

    def test_deploy_runs_once(self):
        self.manifest()
        self.assert_ok()
        self.assert_ok()
        self.assertEqual(self.deploy_count(), 1)

    def test_redeploy_runs_every_time(self):
        self.manifest(redeploy=True)
        self.assert_ok()
        self.assert_ok()
        self.assertEqual(self.deploy_count(), 2)

    def test_deploy_failure_removes_folder(self):
        self.make_file('pkg/status', b'4')
        self.manifest()
        self.assert_fails('deploy failed with exit code 4')
        self.assertFalse((self.dep / 'pkg').exists())
        self.assert_fails('deploy failed')
        self.assertEqual(self.deploy_count(), 2)

    def test_redeploy_failure_keeps_folder(self):
        self.manifest(redeploy=True)
        self.assert_ok()
        (self.dep / 'pkg' / 'status').write_text('5')
        self.assert_fails('deploy failed with exit code 5')
        self.assertTrue((self.dep / 'pkg' / '.tinydep').exists())


class CommandLineTest(TinydepTestCase):
    def setUp(self):
        super().setUp()
        self.make_file('a.h')
        self.make_file('b.h')
        self.write_manifest('[a]\nfetch = "$COPY a.h"\nprobe = "a.h"\n', 'one.toml')
        self.write_manifest('[b]\nfetch = "$COPY b.h"\nprobe = "b.h"\n', 'two.toml')

    def test_glob_pattern(self):
        self.assert_ok(manifests=[str(self.tmp / '*.toml')])
        self.assertTrue((self.dep / 'a' / 'a.h').exists())
        self.assertTrue((self.dep / 'b' / 'b.h').exists())

    def test_pattern_without_match(self):
        self.assert_fails('no manifest matches', manifests=[str(self.tmp / '*.none')])

    def test_duplicate_names(self):
        self.write_manifest('[a]\nfetch = "$COPY b.h"\nprobe = "b.h"\n', 'three.toml')
        self.assert_fails('a: already defined in', manifests=[str(self.tmp / 'one.toml'), str(self.tmp / 'three.toml')])
        self.assertTrue((self.dep / 'a' / 'a.h').exists())

    def test_continues_after_failure(self):
        self.write_manifest('[bad]\nfetch = "$COPY FAIL"\nprobe = "x"\n', 'bad.toml')
        self.assert_fails('bad: fetch failed', manifests=[str(self.tmp / 'bad.toml'), str(self.tmp / 'two.toml')])
        self.assertTrue((self.dep / 'b' / 'b.h').exists())

    def test_invalid_manifest_does_not_stop_others(self):
        self.write_manifest('[x\n', 'bad.toml')
        self.assert_fails('invalid TOML', manifests=[str(self.tmp / 'bad.toml'), str(self.tmp / 'two.toml')])
        self.assertTrue((self.dep / 'b' / 'b.h').exists())

    def test_default_paths_in_current_folder(self):
        tool, work = self.tmp / 'tool', self.tmp / 'work'
        tool.mkdir()
        work.mkdir()
        shutil.copy(tinydep.__file__, tool / 'tinydep.py')
        (work / 'tinydep.toml').write_text('[a]\nfetch = "$COPY a.h"\nprobe = "a.h"\n')
        result = subprocess.run([sys.executable, '-I', str(tool / 'tinydep.py')], cwd=work,
                                env=self.environ, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((work / 'dep' / 'a' / 'a.h').exists())
        self.assertTrue((work / '.cache').is_dir())
        self.assertFalse((tool / 'dep').exists())

    def test_directory_option(self):
        work = self.tmp / 'work'
        work.mkdir()
        (work / 'tinydep.toml').write_text('[a]\nfetch = "$COPY a.h"\nprobe = "a.h"\n')
        (work / 'extra.toml').write_text('[b]\nfetch = "$COPY b.h"\nprobe = "b.h"\n')
        self.make_file('b.h')
        run = lambda *argv: tinydep.main(['-C', str(work), *argv])
        with unittest.mock.patch.dict(os.environ, self.environ), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run(), 0)
            self.assertEqual(run('--dep-dir', 'other', '*.toml'), 0)
        self.assertTrue((work / 'dep' / 'a' / 'a.h').exists())
        self.assertTrue((work / '.cache').is_dir())
        self.assertTrue((work / 'other' / 'a' / 'a.h').exists())
        self.assertTrue((work / 'other' / 'b' / 'b.h').exists())

    @unittest.skipIf(shutil.which('git') is None, 'git is not installed')
    def test_git_clone(self):
        repo = self.src / 'repo'
        repo.mkdir()
        (repo / 'include').mkdir()
        (repo / 'include' / 'g.h').write_text('g')
        git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', '-c', 'init.defaultBranch=main', '-c', 'advice.detachedHead=false']
        for command in (['init', '-q'], ['add', '.'], ['commit', '-q', '-m', 'init'], ['tag', 'v1']):
            subprocess.run(git + command, cwd=repo, check=True)
        environ = {**self.environ, 'REPO': tinydep._quote(repo.as_uri())}
        self.write_manifest('[g]\nfetch = "git -c advice.detachedHead=false clone -q --depth 1 --branch v1 $REPO ."\nprobe = "include/g.h"\n')
        self.assert_ok(environ=environ)
        self.assertTrue((self.dep / 'g' / 'include' / 'g.h').exists())
        self.assertFalse((self.dep / 'g' / '.git').exists())
        self.assertFalse(any((self.cache / 'files').glob('*')) if (self.cache / 'files').exists() else False)

    def test_nested_tinydep(self):
        child = self.src / 'child'
        child.mkdir()
        shutil.copy(tinydep.__file__, child / 'tinydep.py')
        (child / 'tinydep.toml').write_text('[leaf]\nfetch = "$COPY a.h"\nprobe = "a.h"\n')
        self.write_manifest('[child]\nfetch = "$COPY child"\nprobe = "tinydep.toml"\n'
                            'deploy = "${PYTHON} tinydep.py"\nredeploy = true\n')
        self.assert_ok()
        self.assertTrue((self.dep / 'child' / 'dep' / 'leaf' / 'a.h').exists())
        self.assertTrue((self.dep / 'child' / 'dep' / 'leaf' / '.tinydep').exists())
        tinydep._remove_tree(self.dep / 'child' / 'dep')
        self.assert_ok()
        self.assertTrue((self.dep / 'child' / 'dep' / 'leaf' / 'a.h').exists())


if __name__ == '__main__':
    unittest.main()
