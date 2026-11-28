# spyder-gitlens

## 개발 환경 설치

Git과 Python 3.13 이상이 필요하다. Spyder를 실행할 Python 환경에서 저장소 루트의 `python -m pip install -r requirements.txt`를 실행하면 플러그인과 개발 도구가 설치된다.

터미널까지 설치하려면 `ok97465/spyder-terminal` 포크에서 JavaScript 자산이 포함된 소스 배포본을 먼저 빌드한다. Node.js 18 이상과 npm이 필요하다. 아래 명령은 macOS와 Linux 셸에서 저장소 루트를 기준으로 실행한다. [터미널 포크의 개발 문서](https://github.com/ok97465/spyder-terminal/blob/10e4d83a15e02a9fda72e945761574f2f94126aa/README.rst#development-and-contribution)

```sh
python -m pip install setuptools
spyder_terminal_src=$(mktemp -d)
git clone https://github.com/ok97465/spyder-terminal.git "$spyder_terminal_src"
git -C "$spyder_terminal_src" checkout --detach 10e4d83a15e02a9fda72e945761574f2f94126aa
(cd "$spyder_terminal_src" && python setup.py sdist)
python -m pip install -e '.[dev,terminal]' \
    "$spyder_terminal_src/dist/spyder_terminal-1.4.0.dev0.tar.gz"
```

고정된 터미널 포크를 사용할 때는 PySide6로 Spyder를 실행한다. 이 포크는 PyQt6에서 제공하지 않는 Qt WebEngine 열거형 이름을 사용한다. Spyder 6.2.0a4에서 PySide6 6.9.2로 확인했다.

```sh
python -m pip install 'PySide6==6.9.2'
QT_API=pyside6 spyder
```

## 사용

Spyder의 **Window → Window layouts → GitLens**에서 Source Control, Graph, Source Diff, 설치된 Terminal을 한 화면에 배치한다. Source Control 도구 모음에서도 이 레이아웃을 열 수 있다.

- Spyder 프로젝트를 열면 해당 폴더를 포함하는 Git 저장소를 표시한다. Source Control의 폴더 버튼으로 다른 저장소를 열 수 있다.
- Files 탐색기에서 파일·폴더 이름을 변경하거나 삭제할 때, 그리고 Editor에서 파일을 저장할 때 Changes가 자동으로 갱신된다. 연속 작업은 약 2초 동안 모아 백그라운드에서 Git 상태를 한 번 읽는다. 탐색기의 이동·붙여넣기와 Editor의 복사본 저장에는 Source Control의 새로고침을 사용한다.
- Changes의 파일 행에서 `+`로 스테이징하고, 되돌리기 버튼으로 파일의 작업 트리 변경을 취소할 수 있다. Changes 그룹의 `+`는 저장소의 변경을 한꺼번에 스테이징한다. Staged Changes에서 `−`로 스테이징을 해제하고, 목록 위에서 메시지를 입력해 커밋한다.
- 수정되거나 이름이 바뀐 파일은 Source Diff 왼쪽에 원본, 오른쪽에 현재 내용이 표시된다. **Staged Changes**를 선택하면 오른쪽에 읽기 전용 인덱스 버전이 표시된다. 가운데 `→`와 `+`로 작업 트리 변경 구간을 각각 되돌리거나 스테이징할 수 있다. 스테이징과 해제 후에도 열어 둔 비교가 유지된다.
- Source Diff의 코드에 Spyder Editor의 구문 테마가 적용된다. 줄 번호 옆 `+`와 `−`로 추가·삭제 위치를 확인할 수 있다. **Changes**에서 쓰기 가능한 작업 트리 텍스트를 클릭하면 오른쪽 편집 칸에 포커스가 간다. `Tab`은 Spyder의 들여쓰기 설정을 따르고, `Enter`는 현재 줄의 들여쓰기를 이어 간다.
- `spyder-okvim`이 설치되어 있으면 오른쪽 작업 트리 편집기에서 Vim 키를 사용할 수 있다. `/`와 `?`는 Qt 정규식 검색을 미리 보여 주며 `Esc`로 취소하면 이전 위치와 선택이 복원된다. `n`과 `N`은 작업 트리 탭을 바꾼 뒤에도 마지막 검색을 반복한다. Normal 모드에서 `u`는 실행 취소, `Ctrl+R`은 다시 실행이다.
- 파일별 비교는 각 탭에서 열리며 같은 파일의 작업 트리와 인덱스 비교도 별도 탭으로 표시된다. 다른 파일을 열거나 탭을 바꿔도 각 탭의 미저장 편집 내용과 실행 취소 기록이 유지된다. 미저장 탭에는 `*`가 표시되며 닫기 전에 편집 내용을 버릴지 확인한다. **Save**, **File → Save**, Spyder의 저장 단축키는 활성 탭을 저장하고 비교와 변경 목록을 갱신한다.
- 삭제된 파일과 스테이징된 새 파일은 읽기 전용으로 한 칸에 표시된다. Changes에서 삭제를 되돌릴 때는 **Restore File**로 확인하고, 미리보기에 표시된 인덱스 버전을 복원한다.
- 미추적 텍스트와 빈 파일은 오른쪽의 Spyder Editor에서 열린다. 지원되는 이미지는 미리보기로 표시하고, 다른 바이너리 파일에는 안내를 표시한다.
- Graph에는 커밋 제목, 작성자, 브랜치와 추적 브랜치 대비 앞선·뒤처진 커밋 수가 표시된다. 수정 파일은 왼쪽에 첫 번째 부모, 오른쪽에 선택한 커밋의 버전을 표시한다. 추가 파일은 선택한 커밋에서, 삭제 파일은 첫 번째 부모에서 읽어 온다. 커밋 파일은 Source Diff의 별도 읽기 전용 탭에서 열린다.
- 터미널 버튼으로 저장소 루트에 새 세션을 연다. 터미널에서 Git 명령을 실행한 뒤 Source Control에서 새로고침한다.

Git 동작의 회귀 테스트는 `python -m unittest discover -s tests -v`로 실행한다.
