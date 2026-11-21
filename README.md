# spyder-gitlens

## 개발 환경 설치

Spyder를 실행할 Python 3.13 이상 환경에서 저장소 루트의 `python -m pip install -r requirements.txt`를 실행하면 Spyder와 개발 도구가 설치된다.

터미널까지 설치하려면 `ok97465/spyder-terminal` 포크에서 JavaScript 자산이 포함된 소스 배포본을 먼저 빌드한다. Git, Node.js 18 이상, npm이 필요하다. 아래 명령은 macOS와 Linux 셸에서 저장소 루트를 기준으로 실행한다. [터미널 포크의 개발 문서](https://github.com/ok97465/spyder-terminal/blob/10e4d83a15e02a9fda72e945761574f2f94126aa/README.rst#development-and-contribution)

```sh
python -m pip install setuptools
spyder_terminal_src=$(mktemp -d)
git clone https://github.com/ok97465/spyder-terminal.git "$spyder_terminal_src"
git -C "$spyder_terminal_src" checkout --detach 10e4d83a15e02a9fda72e945761574f2f94126aa
(cd "$spyder_terminal_src" && python setup.py sdist)
python -m pip install -e '.[dev,terminal]' \
    "$spyder_terminal_src/dist/spyder_terminal-1.4.0.dev0.tar.gz"
```
