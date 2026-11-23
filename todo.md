# spyder-gitlens 첫 버전

열린 저장소에서 변경 파일을 검토하고 커밋하거나, Graph에서 과거 커밋의 변경을 살펴볼 수 있게 한다. Interactive rebase 등 고급 Git 작업은 아래 터미널에서 사용자가 직접 실행한다.

## 화면 배치

```text
┌──────────────────┬─────────────────────────────────┐
│ Source Control   │                                 │
│                  │ Source Diff                     │
├──────────────────┤                                 │
│ Graph            ├─────────────────────────────────┤
│                  │ Spyder Terminal                 │
└──────────────────┴─────────────────────────────────┘
```

왼쪽에는 Source Control을 위에, Graph를 아래에 배치한다. 오른쪽은 Source Diff에 넓게 할당하고, 그 아래에 기존 `spyder-terminal`을 둔다.

## 1. 실행 환경과 화면 골격

- [x] Python 3.13 환경에서 Spyder 6.2.0a4를 실행하고, `pyproject.toml`의 `spyder.plugins` 진입점을 통해 플러그인이 로드되는지 확인한다. [Spyder 플러그인 개발 문서](https://spyder-ide.github.io/spyder-api-docs/plugin_development.html)
- [x] Spyder 6.2.0a4와 호환되는 `ok97465/spyder-terminal` 포크를 [설치 절차](README.md#개발-환경-설치)에 따라 설치한다. GitLens와 함께 로드한 뒤 터미널 패널에서 셸 입력을 확인한다.
- [x] Spyder의 레이아웃 기능으로 Source Control, Graph, diff, 터미널을 위와 같이 배치한다. [Spyder 레이아웃 API](https://github.com/spyder-ide/spyder/blob/v6.2.0a4/spyder/plugins/layout/plugin.py)

## 2. Source Control과 작업 트리 diff

- [x] 열린 Spyder 프로젝트에서 Git 저장소 루트를 찾고, 필요하면 폴더를 직접 선택할 수 있게 한다. 한 번에 저장소 하나를 표시하고 현재 브랜치와 새로고침 버튼을 제공한다.
- [x] 변경 파일을 스테이징됨, 스테이징되지 않음, 미추적 상태로 보여 준다. 한 파일에 스테이징된 변경과 스테이징되지 않은 변경이 함께 있으면 양쪽에서 각각 선택할 수 있게 한다.
- [x] 선택한 파일의 diff를 오른쪽에 표시한다. 스테이징된 변경은 `HEAD`와 인덱스, 스테이징되지 않은 변경은 인덱스와 작업 트리를 비교한다. `HEAD`가 아직 없는 저장소에서는 빈 트리와 인덱스를 비교한다. 스테이징된 새 파일과 삭제된 파일은 한 칸에 버전을 표시한다. 미추적 텍스트는 Editor에서 열고, 이미지와 바이너리 파일은 Source Diff에서 미리보기 또는 상태 메시지를 표시한다.
- [x] 파일 단위 스테이징과 스테이징 해제, 메시지를 입력해 스테이징된 변경을 커밋하는 기능을 연결한다. 작업 후 변경 목록과 diff를 갱신하고, 커밋 후 Graph에도 새 커밋을 반영한다.
- [x] Editor 저장과 Files의 이름 변경 후 변경 목록이 자동으로 갱신되는지 확인한다. 삭제된 파일의 복원과 Changes 전체 스테이징도 확인한다.
- [x] 밝은 테마와 어두운 테마에서 Source Diff의 양쪽 코드에 구문 강조가 적용되는지 확인한다. 스테이징되지 않은 Python 파일을 왼쪽 원본이 보이는 상태에서 오른쪽 창에 직접 편집하고, 기본 저장 단축키로 저장한 뒤 작업 트리와 비교 화면을 확인했다. 같은 파일이 Editor에서 열려 있을 때는 저장된 내용을 다시 불러오고, Editor에 미저장 변경이 있으면 보호하는지 확인했다.
- [x] Spyder 6.2.0a4와 Python 3.13에서 Changes의 `M` 행을 클릭하면 오른쪽 편집 칸에 포커스가 가고, 방향키로 변경 목록을 이동할 때는 목록에 포커스가 남는지 확인했다. 다른 Editor 탭에 미저장 변경이 있는 상태에서 Spyder의 저장 단축키와 File 메뉴의 Save 동작을 확인했다. 오른쪽의 실행 취소·다시 실행 단축키와 왼쪽의 Copy 동작도 확인했다.
- [x] macOS에서 Source Diff를 분리한 뒤 Enter로 들여쓰기를 유지하고 Spyder의 저장 단축키로 저장했다. CRLF와 LF가 섞인 파일을 편집한 뒤 기존 줄바꿈이 유지되는지 확인했다.
- [x] Spyder 6.2.0a4와 Python 3.13에서 `core.autocrlf=input` 저장소의 CRLF 변경을 Source Diff의 `→`로 원복하면 파일이 Changes에서 바로 사라지는지 확인했다. Source Diff를 닫은 뒤 Refresh를 눌렀을 때와 외부에서 원복한 뒤 Refresh를 눌렀을 때도 파일이 표시되지 않는지 확인했다.
- [x] 편집 중 외부에서 파일을 바꾸고 새로고침하거나 Changes 및 Graph에서 다른 항목을 선택해도 초안이 유지되는지 확인했다. 저장 시 충돌이 표시되고 디스크의 변경이 보존되는지, 편집 취소 시 초안 보존과 버리기를 선택할 수 있는지 확인했다.
- [x] `git stash pop`으로 발생한 수정·삭제, 양쪽 수정, 양쪽 추가 충돌을 Changes에서 선택해 Source Diff의 비교 내용과 충돌 안내를 확인했다. 작업 파일을 삭제하면 삭제 diff가 표시되고, 해당 삭제를 스테이징하면 충돌 미리보기가 닫힌다.

## 3. Graph와 커밋 diff

- [x] 최근 커밋의 분기와 병합 관계, 브랜치 표시, 짧은 해시와 커밋 제목을 보여 준다.
- [x] 커밋을 선택하면 변경 파일 목록을 보여 주고, 파일을 선택하면 오른쪽에 해당 diff를 표시한다. 병합 커밋은 첫 번째 부모, 최초 커밋은 빈 트리를 기준으로 비교한다.
- [x] Graph에서 커밋에 추가된 Python 파일을 선택해 구문 강조가 적용된 읽기 전용 스냅샷을 확인했다.
- [x] Spyder 6.2.0a4와 Python 3.13에서 미저장 작업 트리 초안을 둔 채 Graph의 과거 커밋을 탐색했다. 수정 파일의 부모·커밋 비교와 추가·삭제 파일의 읽기 전용 내용을 확인했다. **Back to Working Draft**로 돌아와 실행 취소·다시 실행과 저장을 확인했다.
- [x] Graph에서 새로고침할 때 외부 변경이 있어도 작업 트리 초안이 유지되고, 초안으로 돌아와 편집을 모두 실행 취소하면 디스크의 최신 내용이 표시되는지 확인했다.

## 4. 터미널 연동과 완료 검증

- [x] 선택한 저장소 루트에서 새 터미널 세션을 열 수 있게 한다. 터미널에서 Git 명령을 실행한 뒤 새로고침을 누르면 변경 목록, Graph, diff에 현재 저장소 상태가 반영되는지 확인한다.
- [x] 최소 버전 환경에서 저장소 열기 → 파일 diff 확인 → 스테이징 및 커밋 → Graph에서 커밋 다시 확인 흐름을 실행한다. 터미널에서도 같은 저장소를 열어 명령 입력과 갱신을 확인한다.
- [x] Spyder의 밝은 테마와 어두운 테마에서 각각 실행해 Source Control의 상태 표시, diff의 추가·삭제 줄, Graph의 브랜치와 선택 표시를 읽고 구분할 수 있는지 확인한다.
- [x] 공식 Spyder 6.2.0a4에서 Nightfox, Carbonfox, Nordfox, Dracula, Gruvbox, Solarized Dark, Kanagawa Dragon, Spyder Dark·Light, Alabaster, Rosé Pine Dawn, Flexoki Light, VS Code High Contrast Dark·Light를 렌더링했다. 샘플 Python diff의 구문 색상, 변경 기호와 줄 번호가 4.5:1 이상인지 검사하고, 선택 영역, 스테이징·복원 버튼, 편집 화면과 Graph 스냅샷을 확인했다.
- [x] 최초 커밋 전 저장소, Git 저장소가 아닌 폴더, Git 명령 실패, 공백이나 한글이 포함된 파일 경로를 확인한다. 자동 테스트는 변경 상태 분류와 diff 기준 선택처럼 잘못되기 쉬운 동작에 집중한다.

macOS에서 Python 3.13.9, Spyder 6.2.0a4, PySide6 6.9.2와 README에 고정한 터미널 포크로 검증했다. IPython Console을 켠 실행에서는 커널 초기화를 기다린 뒤 프로젝트를 열었다. 터미널을 비활성화한 PyQt6 환경에서도 도킹과 Graph를 확인했다.
