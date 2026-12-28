"""Code that a PHP file runs when it is loaded is searchable.

Route files, plugin bootstraps and scripts consist mostly of top-level
statements, so those must produce chunks next to functions and classes.
"""

from pathlib import Path

import pytest

from chunkhound.core.models.chunk import Chunk
from chunkhound.core.types.common import ChunkType, Language
from chunkhound.parsers.chunk_splitter import CASTConfig
from chunkhound.parsers.parser_factory import ParserFactory, get_parser_factory
from chunkhound.services.research.shared.import_resolver import ImportResolverService

ROUTES = """<?php

use Illuminate\\Support\\Facades\\Route;

require_once __DIR__ . '/helpers.php';
define('APP_ROOT', __DIR__);

register_routes();

Route::get('/users', [UserController::class, 'index'])->name('users.index');

Route::middleware('auth')->group(function () {
    if (config('app.beta')) {
        Route::post('/beta', fn () => 'ok');
    }
});

if (!function_exists('late')) {
    function late() {
        if (PHP_SAPI === 'cli') {
            return 1;
        }
    }
} else {
    trigger_error('late() exists');
}

try {
    boot();
} catch (Exception $e) {
    report($e);
}

echo "ready";
"""


def _parse(code: str, cast_config: CASTConfig | None = None) -> list[Chunk]:
    """Parse PHP source into searchable chunks."""
    parser = ParserFactory().create_parser(Language.PHP, cast_config=cast_config)
    return parser.parse_content(code, Path("test.php"), file_id=1)


@pytest.mark.parametrize(
    "code",
    [ROUTES, ROUTES.replace("use Ill", "namespace App;\n\nuse Ill")],
    ids=["global", "namespaced"],
)
def test_top_level_code_is_chunked_once(code):
    chunks = _parse(code)

    for text in (
        "require_once __DIR__ . '/helpers.php'",
        "define('APP_ROOT', __DIR__)",
        "register_routes();",
        "Route::get('/users'",
        "Route::middleware('auth')",
        "Route::post('/beta'",
        "if (!function_exists('late'))",
        "function late()",
        "trigger_error('late() exists')",
        "boot();",
        "report($e);",
        'echo "ready"',
    ):
        assert sum(text in c.code for c in chunks) == 1, text


@pytest.mark.parametrize(
    ("statement", "name"),
    [
        ("add_action('init', 'my_init');", 'add_action("init")'),
        ("register_routes();", "register_routes"),
        ("$app->handle(...);", "$app->handle"),
        ("$f = function () { if (true) { go(); } };", "$f"),
        ('$app->get("/", $home)->name("home");', '$app->get("/")'),
        ("Route::resource($name, Photos::class);", "Route::resource"),
        ("boot();", "boot"),
        ("App::run();", "App::run"),
        ("$app->run();", "$app->run"),
        ("$app?->run();", "$app?->run"),
        ("foo(...);", "foo"),
        ("$app->boot()->run('x');", "$app->boot"),
        ("foo('');", 'foo("")'),
        ("foo(/* x */ 'a');", 'foo("a")'),
        ('DB::table("a\n    b");', 'DB::table("a b")'),
        (f"foo('{'x' * 51}');", f'foo("{"x" * 50}")'),
        ("foo(' a  b ');", 'foo("a b")'),
        ("$config = ['debug' => true];", "$config"),
        ("$app->debug = true;", "$app->debug"),
        ("(function () { boot(); })();", "statement_line_2"),
        ("foreach ($jobs as $job) { $job->run(); }", "statement_line_2"),
    ],
)
def test_statement_names(statement, name):
    code = f"<?php\n{statement}\n"
    if "/*" in statement:
        # Greedy merging would give the combined chunk the comment's name.
        chunks = _parse(code, CASTConfig(greedy_merge=False))
        assert [c.symbol for c in chunks if c.chunk_type == ChunkType.BLOCK] == [name]
        return

    assert [c.symbol for c in _parse(code)] == [name]


def test_printed_variables_in_a_template_are_not_chunks():
    assert _parse("<h1><?= $title ?></h1>\n<p><?= $body; ?></p>\n") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "include",
    [
        "require __DIR__ . '/lib/db.php';",
        "require_once dirname(__FILE__).'/lib/db.php';",
        'include("./lib/db.php");',
        "include_once 'lib/db.php';",
    ],
)
async def test_includes_resolve_to_project_files(tmp_path, include):
    target = tmp_path / "app" / "lib" / "db.php"
    target.parent.mkdir(parents=True)
    target.write_text("<?php\n")

    resolver = ImportResolverService(get_parser_factory())
    resolved = await resolver.resolve_imports(
        "app/index.php", f"<?php\n{include}\n", tmp_path
    )

    assert resolved == [target]


@pytest.mark.asyncio
@pytest.mark.parametrize("paths", ["relative", "absolute", "both"])
async def test_includes_outside_the_project_are_not_resolved(tmp_path, paths):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "secret.php"
    outside.write_text("<?php\n")
    code = "<?php\n"
    if paths in ("relative", "both"):
        code += "require '../secret.php';\n"
    if paths in ("absolute", "both"):
        code += f"require '{outside.as_posix()}';\n"

    resolver = ImportResolverService(get_parser_factory())
    resolved = await resolver.resolve_imports("index.php", code, project)

    assert resolved == []


@pytest.mark.asyncio
@pytest.mark.parametrize("symlink", [False, True], ids=["direct", "symlink"])
async def test_parent_includes_inside_the_project_resolve(tmp_path, symlink):
    project = tmp_path / "project"
    target = project / "lib" / "db.php"
    target.parent.mkdir(parents=True)
    target.write_text("<?php\n")
    (project / "sub").mkdir()
    if symlink:
        link = tmp_path / "link"
        try:
            link.symlink_to(project, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks unavailable")
        project = link

    resolver = ImportResolverService(get_parser_factory())
    resolved = await resolver.resolve_imports(
        "sub/a.php", "<?php\nrequire '../lib/db.php';\n", project
    )

    assert resolved == [target.resolve()]
