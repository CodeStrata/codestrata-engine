"""Every rule finds what it is for, and stays silent on the safe form of the same code."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import pytest
from pydantic import ValidationError
from tests.rules.repository import check

from codestrata.contracts import Severity
from codestrata.rules.model import load_catalog, parse_catalog

# In two parts, so that no scanner takes this file for a leak.
AWS = "AKIA" + "Q3EXR7JH2LK9MNPZ"
KEY = "-----BEGIN RSA " + "PRIVATE KEY-----"
BODY = "MIIEowIBAAKCAQEAw3f8Zk2q9vX7bN1cR5tY8uJ4"
RANDOM = "x9$Kq2" + "Lm7#vR4pZ"
EXAMPLE = "AKIA" + "IOSFODNN7EXAMPLE"

# The rule, the file, code with a finding, and code without.
CASES: list[tuple[str, str, str, str]] = [
    ("security.private-key-material", "deploy.cfg", f"{KEY}\n{BODY}\n", f"check('{KEY}')\n"),
    ("security.private-key-material", "k.json", f'{{"k": "{KEY}\\n{BODY}"}}', '{"k": "-----"}'),
    ("security.provider-token", "a.py", f'x = "{AWS}"\n', f'x = "{EXAMPLE}"\n'),
    ("security.provider-token", "notes.md", f"use {AWS}\n", "use AKIA\n"),
    (
        "security.credential-literal",
        "app.yml",
        f"db:\n  password: '{RANDOM}'\n",
        "db:\n  password: ${DB_PASSWORD}\n  passwordPolicy: strict7\n  token: access_level\n",
    ),
    (
        "security.credential-literal",
        "app.properties",
        "spring.datasource.password=Tr0ub4dor\n",
        "spring.datasource.password=\nmax_tokens=4096\ntoken.ttl=3600\n",
    ),
    (
        "security.credential-literal",
        "web.config",
        '<add name="Db" connectionString="Server=x;Password=Tr0ub4dor;" />',
        '<add name="Db" connectionString="Server=x;Integrated Security=true" />',
    ),
    (
        "security.credential-literal",
        "settings.json",
        '{"apiKey": "9f8e7d6c5b4a39281706"}',
        '{"apiKeyName": "9f8e7d6c5b4a39281706", "tokenUrl": "https://example.com"}',
    ),
    (
        "security.credential-literal",
        "design.json",
        '{"accent_token": "9f8e7d6c5b4a39281706"}',
        '{"accent_token": "brand_500", "dark_background_token": "colors.brand_500"}',
    ),
    (
        "security.placeholder-credential",
        "app.yml",
        "password: changeme\n",
        "password: ''\nuser: changeme\n",
    ),
    (
        "security.tls-verification-disabled",
        "app.yml",
        "http:\n  verify_ssl: false\n",
        "http:\n  verify_ssl: true\nproves_insecure: true\n",
    ),
    (
        "security.tls-verification-disabled",
        "a.toml",
        "insecure_skip_verify = true\n",
        "insecure_skip_verify = false\n",
    ),
    (
        "security.hostname-verification-disabled",
        "app.yml",
        "check_hostname: no\n",
        "check_hostname: yes\n",
    ),
    (
        "security.authentication-disabled",
        "app.yml",
        "auth_enabled: false\n",
        "auth_enabled: true\nauthentication_deferred: false\n",
    ),
    (
        "security.permissive-cors-origin",
        "app.yml",
        'cors:\n  allowed_origins: "*"\n',
        "cors:\n  allowed_origins: https://example.com\n",
    ),
    ("security.debug-enabled", "app.ini", "[app]\ndebug = true\n", "[app]\ndebug = false\n"),
    ("security.debug-enabled", "app.cfg", "DEBUG=1\n", "# DEBUG=1\n"),
    # Command injection
    (
        "security.command-injection",
        "a.py",
        "import os\ndef f(x):\n    os.system('ls ' + x)\n",
        "import os, shlex\ndef f(x):\n    os.system('ls')\n    os.system('ls ' + shlex.quote(x))\n",
    ),
    (
        "security.command-injection",
        "a.py",
        "from subprocess import run as r\ndef f(x):\n    r(f'ls {x}', shell=True)\n",
        "from subprocess import run as r\ndef f(x):\n    r(['ls', x])\n    r('ls', shell=True)\n",
    ),
    (
        "security.command-injection",
        "a.js",
        "const { exec: go } = require('child_process');\nfunction f(x) { go(`ls ${x}`); }\n",
        "const { exec } = require('./own');\nfunction f(x) { exec(`ls ${x}`); /a/.exec(x); }\n",
    ),
    (
        "security.command-injection",
        "a.js",
        "function f(x) { require('child_process').execSync('ls ' + x); }\n",
        "function f(x) { require('child_process').execFile('ls', [x]); }\n",
    ),
    (
        "security.command-injection",
        "A.java",
        'class A { void f(String x) { Runtime.getRuntime().exec("ls " + x); } }\n',
        'class A { void f(String x) { Runtime.getRuntime().exec("ls"); } }\n',
    ),
    (
        "security.command-injection",
        "A.cs",
        'class A { void F(string x) { Process.Start("cmd", $"/c {x}"); } }\n',
        'class A { void F(string x) { Process.Start("cmd", "/c dir"); } }\n',
    ),
    (
        "security.command-injection",
        "a.php",
        "<?php shell_exec('ls ' . $x);\n",
        "<?php shell_exec('ls ' . escapeshellarg($x)); $db->exec($x);\n",
    ),
    # Code injection
    ("security.code-injection", "a.py", "def f(x):\n    return eval(x)\n", "eval('1 + 1')\n"),
    (
        "security.code-injection",
        "a.py",
        "def f(x):\n    exec(x)\n",
        "def eval(x): ...\ndef f(x):\n    eval(x)\n    x.exec(x)\n",
    ),
    ("security.code-injection", "a.js", "f = (x) => new Function(x);\n", "new Function('1');\n"),
    ("security.code-injection", "a.php", "<?php eval($x);\n", "<?php eval('return 1;');\n"),
    # SQL
    (
        "security.sql-injection",
        "a.py",
        "def f(c, x):\n    c.execute(f'SELECT a FROM t WHERE b = {x}')\n",
        "T = 't'\ndef f(c, x):\n    c.execute('SELECT a FROM t WHERE b = ?', (x,))\n",
    ),
    (
        "security.sql-injection",
        "a.py",
        "def f(c, x):\n    sql = 'DELETE FROM t WHERE b = %s' % x\n    c.execute(sql)\n",
        "def f(c, x):\n    c.execute('hello %s' % x)\n",
    ),
    (
        "security.sql-injection",
        "a.py",
        "def f(c, x):\n    c.execute('SELECT a FROM t WHERE b = {}'.format(x))\n",
        "LIMIT = 5\ndef f(c):\n    c.execute(f'SELECT a FROM t LIMIT {LIMIT}')\n",
    ),
    (
        "security.sql-injection",
        "a.ts",
        "function f(db: any, x: string) { db.query(`SELECT a FROM t WHERE b = ${x}`); }\n",
        "function f(db: any, x: string) { db.query('SELECT a FROM t WHERE b = $1', [x]); }\n",
    ),
    (
        "security.sql-injection",
        "A.java",
        'class A { void f(S s, String x) { s.executeQuery("SELECT a FROM t WHERE b=" + x); } }\n',
        'class A { void f(S s, String x) { s.executeQuery("SELECT a FROM t"); } }\n',
    ),
    (
        "security.sql-injection",
        "A.cs",
        'class A { void F(string x) { new SqlCommand("SELECT a FROM t WHERE b=" + x); } }\n',
        'class A { void F(string x) { var c = new SqlCommand("SELECT a FROM t WHERE b=@b"); } }\n',
    ),
    (
        "security.sql-injection",
        "a.php",
        '<?php $db->query("SELECT a FROM t WHERE b = $x");\n',
        '<?php $db->query("SELECT a FROM t");\n',
    ),
    # Deserialization
    (
        "security.unsafe-deserialization",
        "a.py",
        "import pickle\ndef f(x):\n    return pickle.loads(x)\n",
        "import json, pickle\ndef f(x):\n    pickle.dumps(x)\n    return json.loads(x)\n",
    ),
    (
        "security.unsafe-deserialization",
        "a.py",
        "import yaml\ndef f(x):\n    return yaml.load(x, Loader=yaml.Loader)\n",
        "import yaml\ndef f(x):\n    yaml.load(x, Loader=yaml.SafeLoader)\n    yaml.safe_load(x)\n",
    ),
    (
        "security.unsafe-deserialization",
        "A.java",
        "class A { void f(I i) { new ObjectInputStream(i).readObject(); } }\n",
        "class A { void f(I i) { new BufferedInputStream(i).read(); } }\n",
    ),
    (
        "security.unsafe-deserialization",
        "A.cs",
        "class A { void F() { var b = new BinaryFormatter(); } }\n",
        "class A { void F() { var b = new JsonFormatter(); } }\n",
    ),
    (
        "security.unsafe-deserialization",
        "a.php",
        "<?php unserialize($x);\n",
        "<?php unserialize($x, ['allowed_classes' => false]);\n",
    ),
    # Cryptography
    (
        "security.weak-hash",
        "a.py",
        "import hashlib\nh = hashlib.md5(b'')\n",
        "import hashlib\nh = hashlib.md5(b'', usedforsecurity=False)\ng = hashlib.sha256(b'')\n",
    ),
    (
        "security.weak-hash",
        "a.js",
        "const c = require('node:crypto');\nc.createHash('sha1');\n",
        "const c = require('node:crypto');\nc.createHash('sha256');\n",
    ),
    (
        "security.weak-hash",
        "A.java",
        'class A { void f() { MessageDigest.getInstance("MD5"); } }\n',
        'class A { void f() { MessageDigest.getInstance("SHA-256"); } }\n',
    ),
    (
        "security.weak-hash",
        "a.php",
        "<?php $h = md5($password);\n",
        "<?php $h = md5($path);\n",
    ),
    (
        "security.weak-cipher",
        "A.java",
        'class A { void f() { Cipher.getInstance("AES/ECB/PKCS5Padding"); } }\n',
        'class A { void f() { Cipher.getInstance("AES/GCM/NoPadding"); } }\n',
    ),
    (
        "security.weak-cipher",
        "a.py",
        "from Crypto.Cipher import AES\ndef f(k):\n    AES.new(k, AES.MODE_ECB)\n",
        "from Crypto.Cipher import AES\ndef f(k):\n    AES.new(k, AES.MODE_GCM)\n",
    ),
    (
        "security.weak-cipher",
        "A.cs",
        "class A { void F(Aes a) { a.Mode = CipherMode.ECB; } }\n",
        "class A { void F(Aes a) { a.Mode = CipherMode.CBC; } }\n",
    ),
    (
        "security.tls-disabled-in-code",
        "a.py",
        "import requests\nrequests.get('https://x', verify=False)\n",
        "import requests\nrequests.get('https://x', verify=True)\n",
    ),
    (
        "security.tls-disabled-in-code",
        "a.ts",
        "const a = new Agent({ rejectUnauthorized: false });\n",
        "const a = new Agent({ rejectUnauthorized: true });\n",
    ),
    (
        "security.tls-disabled-in-code",
        "a.js",
        "process.env['NODE_TLS_REJECT_UNAUTHORIZED'] = '0';\n",
        "process.env['NODE_TLS_REJECT_UNAUTHORIZED'] = '1';\n",
    ),
    (
        "security.tls-disabled-in-code",
        "A.cs",
        "class A { H h = new H { ServerCertificateCustomValidationCallback = (a, b) => true }; }\n",
        "class A { void F(H h) { h.ServerCertificateCustomValidationCallback = Check; } }\n",
    ),
    (
        "security.tls-disabled-in-code",
        "a.php",
        "<?php curl_setopt($c, CURLOPT_SSL_VERIFYPEER, false);\n",
        "<?php curl_setopt($c, CURLOPT_SSL_VERIFYPEER, true);\n",
    ),
    (
        "security.insecure-random",
        "a.py",
        "import random\ntoken = random.choice('ab')\n",
        "import random, secrets\ntoken = secrets.token_hex()\ncolor = random.choice('ab')\n",
    ),
    (
        "security.insecure-random",
        "a.js",
        "const sessionId = Math.random().toString(36);\n",
        "const jitter = Math.random();\n",
    ),
    (
        "security.unverified-jwt",
        "a.py",
        "import jwt\ndef f(t):\n    jwt.decode(t, options={'verify_signature': False})\n",
        "import jwt\ndef f(t, k):\n    jwt.decode(t, k, algorithms=['RS256'])\n",
    ),
    # What a visitor sends
    (
        "security.html-injection",
        "a.js",
        "function f(e, x) { e.innerHTML = x; }\n",
        "function f(e, x) { e.innerHTML = ''; e.textContent = x; }\n",
    ),
    (
        "security.html-injection",
        "a.tsx",
        "const A = (p: any) => <div dangerouslySetInnerHTML={{ __html: p.x }} />;\n",
        "const A = (p: any) => <div dangerouslySetInnerHTML={{ __html: purify(p.x) }} />;\n",
    ),
    (
        "security.html-injection",
        "a.php",
        "<?php echo 'a' . $_GET['x'];\n",
        "<?php echo htmlspecialchars($_GET['x']); echo $x;\n",
    ),
    ("security.file-inclusion", "a.php", "<?php include $_GET['p'];\n", "<?php include 'a.php';\n"),
    (
        "security.path-traversal",
        "a.py",
        "from flask import request\nopen('d/' + request.args['f'])\n",
        "from flask import request\nopen('d/' + secure_filename(request.args['f']))\nopen('a')\n",
    ),
    (
        "security.path-traversal",
        "a.js",
        "const fs = require('fs');\napp.get('/', (req) => fs.readFileSync(req.query.f));\n",
        "const fs = require('fs');\napp.get('/', (req) => fs.readFileSync('a'));\n",
    ),
    (
        "security.server-side-request",
        "a.js",
        "app.get('/', (req) => fetch(req.query.url));\n",
        "app.get('/', (req) => fetch('https://x/' + req.query.id));\n",
    ),
    (
        "security.open-redirect",
        "a.js",
        "app.get('/', (req, res) => res.redirect(req.query.next));\n",
        "app.get('/', (req, res) => res.redirect('/home'));\n",
    ),
    # Setup in code
    (
        "security.insecure-temp-file",
        "a.py",
        "import tempfile\nn = tempfile.mktemp()\n",
        "import tempfile\nn = tempfile.mkstemp()\n",
    ),
    ("security.debug-server", "a.py", "app.run(debug=True)\n", "app.run(debug=False)\n"),
    (
        "security.xml-external-entities",
        "A.java",
        "class A { void f() { DocumentBuilderFactory.newInstance(); } }\n",
        "class A { void f() { var x = DocumentBuilderFactory.newInstance();\n"
        'x.setFeature("http://apache.org/xml/features/disallow-doctype-decl", true); } }\n',
    ),
    (
        "security.credential-in-code",
        "a.py",
        f"db_password = '{RANDOM}'\n",
        "db_password = os.environ['X9y8Z7w6v5']\ntoken = 'access_token_2'\nPASSWORD = 'password'\n",
    ),
    (
        "security.credential-in-code",
        "a.py",
        f"connect(user='a', password='{RANDOM}')\n",
        "connect(user='a', password=load())\n",
    ),
    (
        "security.credential-in-code",
        "A.java",
        f'class A {{ String apiKey = "{RANDOM}"; }}\n',
        'class A { String apiKey = "api-key"; }\n',
    ),
    (
        "security.insecure-cookie",
        "a.js",
        "res.cookie('a', b, { httpOnly: false });\n",
        "res.cookie('a', b, { httpOnly: true, secure: true });\n",
    ),
    (
        "security.world-writable",
        "a.py",
        "import os\nos.chmod('a', 0o777)\n",
        "import os, stat\nos.chmod('a', 0o750)\nos.chmod('a', m & ~stat.S_IWOTH)\n",
    ),
    # AI models
    (
        "ai.unsafe-model-file",
        "a.py",
        "import torch\nm = torch.load('m.pt')\n",
        "import torch\nm = torch.load('m.pt', weights_only=True)\n",
    ),
    (
        "ai.remote-model-code",
        "a.py",
        "m = AutoModel.from_pretrained('a/b', trust_remote_code=True)\n",
        "m = AutoModel.from_pretrained('a/b')\n",
    ),
    # Workflows
    (
        "ci.unpinned-action",
        ".github/workflows/a.yml",
        "jobs:\n  a:\n    steps:\n      - uses: owner/tool@v1\n",
        "jobs:\n  a:\n    steps:\n      - uses: actions/checkout@v4\n"
        f"      - uses: owner/tool@{'0a' * 20} # v1\n",
    ),
    (
        "ci.script-injection",
        ".github/workflows/a.yml",
        "jobs:\n  a:\n    steps:\n      - run: |\n          echo ok\n"
        '          echo "${{ github.event.issue.title }}"\n',
        "jobs:\n  a:\n    steps:\n      - run: |\n          echo $TITLE\n"
        "        env:\n          TITLE: ${{ github.event.issue.title }}\n",
    ),
    (
        "ci.untrusted-checkout",
        ".github/workflows/a.yml",
        "on: pull_request_target\njobs:\n  a:\n    steps:\n      - uses: actions/checkout@v4\n"
        "        with:\n          ref: ${{ github.event.pull_request.head.sha }}\n",
        "on: pull_request\njobs:\n  a:\n    steps:\n      - uses: actions/checkout@v4\n"
        "        with:\n          ref: ${{ github.event.pull_request.head.sha }}\n",
    ),
    (
        "ci.write-all",
        ".github/workflows/a.yml",
        "permissions: write-all\n",
        "permissions:\n  contents: read\n",
    ),
    # Tests that are off
    (
        "testing.disabled",
        "test_a.py",
        "import pytest\n@pytest.mark.skip(reason='x')\ndef test_a(): ...\n",
        "import pytest\n@pytest.mark.skipif(WINDOWS, reason='x')\ndef test_a(): ...\n",
    ),
    ("testing.disabled", "a.test.ts", "it.skip('a', () => {});\n", "it('a', () => {});\n"),
    (
        "testing.disabled",
        "ATest.java",
        "class ATest { @Disabled @Test void a() {} }\n",
        "class ATest { @Test void a() {} }\n",
    ),
    (
        "testing.disabled",
        "ATests.cs",
        'class ATests { [Fact(Skip = "x")] void A() {} }\n',
        "class ATests { [Fact] void A() {} }\n",
    ),
]


@pytest.fixture(scope="module")
def found(tmp_path_factory: pytest.TempPathFactory) -> dict[str, set[str]]:
    """The rules with a finding, by the folder of the case."""

    root = tmp_path_factory.mktemp("cases")
    files = {}
    for number, (_, name, bad, good) in enumerate(CASES):
        files |= {f"bad{number}/{name}": bad, f"good{number}/{name}": good}
    # Workflows count only at the place where GitHub reads them, in any folder.
    findings, _ = check(root, files)
    result: dict[str, set[str]] = defaultdict(set)
    for finding in findings:
        result[finding.path.partition("/")[0]].add(finding.rule_id)
    return result


@pytest.mark.parametrize("number", range(len(CASES)), ids=lambda n: f"{n}-{CASES[n][0]}")
def test_a_rule_tells_bad_from_good(found: dict[str, set[str]], number: int) -> None:
    rule = CASES[number][0]
    assert rule in found[f"bad{number}"]
    # Safe code must not set off another security rule either.
    allowed = {"quality.test_association"}
    assert {r for r in found[f"good{number}"] - allowed if not r.startswith("ci.unp")} <= (
        set() if rule != "testing.disabled" else {"testing.test-002"}
    )


def test_every_rule_with_checks_has_a_case() -> None:
    catalog = load_catalog()
    checked = {rule.id for rule in catalog.rules if rule.sites or rule.settings or rule.text}
    assert checked == {rule for rule, *_ in CASES}


def test_the_38_rules_of_the_old_engine_are_there() -> None:
    old = """architecture.boundary architecture.concentration architecture.cycles
    architecture.fan-out architecture.framework-leakage
    architecture.invalid-dependency-direction dependency.conflicting-exact-versions
    dependency.duplicate-declaration dependency.mutable-version dependency.unbounded-requirement
    dependency.unresolved-version license.disallowed security.authentication-disabled
    security.credential-literal security.debug-enabled security.hostname-verification-disabled
    security.known_vulnerability security.permissive-cors-origin security.placeholder-credential
    security.private-key-material security.tls-verification-disabled
    maintainability.dependency_age maintainability.hotspot quality.clone_indicator
    quality.complexity quality.nesting quality.test_association technical_debt.deep-nesting
    technical_debt.excessive-branching technical_debt.excessive-parameters
    technical_debt.large-callable technical_debt.oversized-type testing.ci_gap testing.disabled
    testing.test-001 testing.test-002 testing.test-003 testing.test-005""".split()
    assert len(old) == 38
    assert set(old) <= {rule.id for rule in load_catalog().rules}


def test_every_security_rule_names_a_weakness_and_no_rule_claims_a_certificate() -> None:
    for rule in load_catalog().rules:
        if rule.id.startswith("security."):
            assert any(tag.startswith("CWE-") for tag in rule.controls), rule.id
            assert rule.severity is not Severity.INFO
        text = f"{rule.title} {rule.message} {rule.help}".lower()
        assert "compliant" not in text and "certified" not in text


@pytest.mark.parametrize(
    "change",
    [
        "same_as: a.missing",
        "yields_to: [a.missing]\n    unavailable: x",
        "colour: red\n    unavailable: x",
        "signal: a\n    unavailable: x",
        "text: [{line: '('}]",
        "sites: [{languages: [python]}]",
        "settings: [{matches: a}]",
        "",
    ],
)
def test_a_broken_catalog_is_refused(change: str) -> None:
    rule = f"""rules:
  - id: a.rule
    title: a
    category: security
    severity: low
    confidence: low
    message: a
    help: a
    {change}
"""
    with pytest.raises((ValueError, ValidationError)):
        parse_catalog([rule.encode()])


def test_two_rules_cannot_share_an_id() -> None:
    rule = (
        b"rules: [{id: a.b, title: a, category: arch, severity: low, confidence: low, "
        b"message: a, help: a, unavailable: x}]"
    )
    assert parse_catalog([rule]).rule("a.b") is not None
    with pytest.raises(ValueError, match="same id"):
        parse_catalog([rule, rule])


def test_the_digest_changes_with_the_rules() -> None:
    assert parse_catalog([b"rules: []"]).digest != parse_catalog([b"rules: [] "]).digest


def test_the_examples_do_not_depend_on_each_other(tmp_path: Path) -> None:
    findings, _ = check(tmp_path, {"a.py": "import os\ndef f(x):\n    os.system(x)\n"})
    assert [f.rule_id for f in findings] == [
        "ai.missing-instructions",
        "security.command-injection",
    ]
