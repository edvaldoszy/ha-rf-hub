"""Constants shared by the RF Hub integration and its configuration flow."""

from .contracts import DefinitionRef

DOMAIN = "rf_hub"
VENTISOL_PROFILE = DefinitionRef("ventisol.aires", 1)
CONF_PROFILE = "profile"
CONF_IDENTITY = "identity"
CONF_TX = "tx"
CONF_RX = "rx"
