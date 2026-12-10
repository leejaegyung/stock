from abc import ABC, abstractmethod

from anthropic import Anthropic


class BaseAgent(ABC):
    model: str  # set by subclass

    def __init__(self, client: Anthropic) -> None:
        self._client = client

    @property
    @abstractmethod
    def system_prompt(self) -> str: ...

    def _call(self, user_message: str, max_tokens: int = 8192) -> str:
        # Sonnet 5/Opus 5는 thinking을 기본으로 켜고 시작해서(이전 세대는 꺼져 있었음)
        # 같은 max_tokens라도 사고 과정이 일부를 먼저 써버릴 수 있다 — 응답이 잘리지
        # 않도록 기본값을 올려둔다(상한일 뿐이라 실제 쓴 토큰만큼만 과금된다).
        response = self._client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            system=self.system_prompt,
            messages=[{"role": "user", "content": user_message}],
        )
        # Sonnet 5 / Opus 5는 thinking 파라미터를 안 줘도 기본이 adaptive thinking이라
        # (이전 Sonnet 4.6 / Opus 4.8은 꺼져 있었음) content[0]이 더 이상 항상 text가
        # 아니다 — thinking 블록이 앞에 먼저 올 수 있어 text 블록을 찾아서 쓴다.
        return next(b.text for b in response.content if b.type == "text")
