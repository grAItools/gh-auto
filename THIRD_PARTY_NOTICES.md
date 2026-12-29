# Third-party notices

## harness-action

`src/gh_auto/` is a Python port of parts of [maxgfr/harness-action](https://github.com/maxgfr/harness-action) (at `764d91c`, v2.4.6, with the later fixes that apply here up to `d249160`, v2.4.24), and `tests/fixtures/events/` is copied from its `test/fixtures/events/`. harness-action is distributed under the MIT License:

> MIT License
> 
> Copyright (c) 2026 maxgfr
> 
> Permission is hereby granted, free of charge, to any person obtaining a copy
> of this software and associated documentation files (the "Software"), to deal
> in the Software without restriction, including without limitation the rights
> to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
> copies of the Software, and to permit persons to whom the Software is
> furnished to do so, subject to the following conditions:
> 
> The above copyright notice and this permission notice shall be included in all
> copies or substantial portions of the Software.
> 
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
> IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
> FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
> AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
> LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
> OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
> SOFTWARE.

## GridTools/ci-workflows

`harnesses/` (the install scripts, `package.json`, lockfiles and `node.pin`) is copied unchanged from [GridTools/ci-workflows](https://github.com/GridTools/ci-workflows) at `fce7201` (`agent-review/harnesses/`), and the harness settings in `src/gh_auto/adapters/` draw on its `run.sh` adapters. It is distributed under the BSD 3-Clause License, © 2026 ETH Zurich; the full text is in [`harnesses/LICENSE`](harnesses/LICENSE).
