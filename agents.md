# spyder-gitlens 개발 원칙

## 목표와 지원 환경

- GitLens의 변경 검토와 커밋 이력 탐색 흐름을 Spyder에서 제공한다. 화면은 Spyder의 기본 위젯과 테마를 따른다.
- Spyder `6.2.0a4` 이상과 Spyder를 실행하는 Python `3.13` 이상을 대상으로 한다. 최소 버전 조합에서 플러그인 로드와 핵심 작업 흐름을 확인한다. [Spyder 6.2.0a4 릴리스](https://github.com/spyder-ide/spyder/releases/tag/v6.2.0a4)
- 첫 버전의 기능과 완료 기준은 [todo.md](todo.md)를 따른다. Interactive rebase는 사용자가 `spyder-terminal`에서 직접 수행한다.

## 구현 원칙

- 가독성을 최우선으로 둔다. 현재 기능에 필요한 코드만 작성하고, 흐름을 따라가기 쉬운 이름과 직접적인 제어 흐름을 사용한다.
- Spyder가 요구하는 플러그인과 메인 위젯 클래스부터 시작한다. 추가 클래스, 래퍼, 추상화는 현재 코드의 책임을 더 명확하게 할 때만 도입한다. [Spyder 플러그인 개발 문서](https://spyder-ide.github.io/spyder-api-docs/plugin_development.html)
- 기본 위젯은 Spyder 테마를 따르게 둔다. 직접 지정하는 UI 색상은 활성 `spyder-themes` 테마를 반영하는 `spyder.utils.palette.SpyderPalette`에서 가져온다. diff 추가·삭제에는 각각 `COLOR_SUCCESS_*`와 `COLOR_ERROR_*`, Graph에는 팔레트의 강조 색상을 사용한다. [Spyder 6.2 팔레트](https://github.com/spyder-ide/spyder/blob/v6.2.0a4/spyder/utils/palette.py), [테마 색상 매핑](https://github.com/spyder-ide/spyder-themes/blob/main/spyder/mappings.yaml)
- Git CLI를 사용한다. 저장소 경로를 명시하고 명령과 인자를 목록으로 전달한다. 변경 목록처럼 파싱이 필요한 출력은 Git의 기계 판독용 형식과 NUL 구분자를 사용한다.
- Git 작업이 진행되는 동안 화면은 응답할 수 있어야 한다. Git 오류는 사용자가 확인할 수 있게 표시하고, 변경 작업이 끝나면 실제 저장소 상태를 다시 읽는다.
- 터미널은 기존 `spyder-terminal` 패널을 재사용하고 Spyder의 도킹과 레이아웃 기능으로 배치한다. [Spyder 레이아웃 API](https://github.com/spyder-ide/spyder/blob/v6.2.0a4/spyder/plugins/layout/plugin.py), [Spyder Terminal 문서](https://docs.spyder-ide.org/current/plugins/terminal.html)

## 코드 스타일

- 함수와 메서드의 입력 인자에 타입 힌트를 붙인다.
- Docstring은 Google 스타일을 따른다. `Args`는 `name: 설명` 형식으로 쓰고 타입 표기는 함수 시그니처에 둔다.
- Python 코드를 작성하거나 수정한 뒤 저장소 루트에서 `python -m isort .`를 실행하고 이어서 `python -m black .`을 실행한다.

## 검증 원칙

- 자동 테스트는 실패했을 때 실제 사용 흐름의 회귀를 드러내는 경우에 추가한다. Git 상태나 diff는 임시 저장소에서 실제 Git 명령으로 검증한다. 순수 파싱 로직은 그 동작을 검증하는 데 필요한 입력만 직접 테스트한다.
- 도킹, 화면 선택 연동, 터미널 입력처럼 Spyder 안에서 확인해야 하는 동작은 실제 실행 환경에서 수동으로 검증한다. 확인한 항목을 `todo.md`에 표시한다.
