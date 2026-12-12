"""Errores accionables: siempre dicen qué pasó y cómo arreglarlo."""


class SnowblameError(Exception):
    """Error esperado (exit code 1). `hint` es la sugerencia de arreglo."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint
