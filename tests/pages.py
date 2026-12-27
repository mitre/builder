"""The page of the plugin without a browser: node runs its script and fills in its table."""
import asyncio
import json
import shutil
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parents[1] / 'gui' / 'views' / 'builder.vue'

# Stands in for the browser and asks the server at `address`. Prints the head of the table and a row for each entry.
RUN = r"""
const { page, address, headers } = JSON.parse(process.argv[1]);
const text = require('fs').readFileSync(page, 'utf8'), opened = [];
const get = async (path) => {
  const response = await fetch(address + path, { headers });
  if (!response.ok) throw new Error(`${response.status} for ${path}`);
  return { data: await response.json() };
};
const known = { ref: (value) => ({ value }), inject: () => ({ get }), onMounted: (run) => opened.push(run) };
const script = text.match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import\s*{([^}]*)}\s*from.*$/gm, 'const {$1} = known;');
const [, entry, name, list] = text.match(/tr\(v-for="\((\w+), (\w+)\) in (\w+)"/);
const [head, cells] = [/^ +th (.*)$/gm, /^ +td {{ (.*) }}$/gm].map((line) => [...text.matchAll(line)].map(([, words]) => words));
(async () => {
  const shown = new Function('known', `${script}; return ${list};`)(known);
  await Promise.all(opened.map((run) => run()));
  const rows = Object.entries(shown.value).map(([key, value]) => cells.map((code) => new Function(entry, name, `return ${code};`)(value, key)));
  console.log(JSON.stringify([head, rows]));
})();
"""

needs_node = pytest.mark.skipif(not shutil.which('node'), reason='needs node')


async def read_table(address, headers):
    """-> The head and the rows of the table on the page, for a user with these headers."""
    process = await asyncio.create_subprocess_exec('node', '-e', RUN, json.dumps(dict(page=str(PAGE), address=address, headers=headers)),
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    output, errors = await asyncio.wait_for(process.communicate(), timeout=60)
    assert errors == b'', errors.decode()
    return json.loads(output)
