# SPDX-FileCopyrightText: 2024 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Error classes for the cinder-volume snap."""


class CinderError(Exception):
    """Base class for all Cinder errors."""


class TLSMaterialStashError(CinderError):
    """Moving TLS material out of or back into snap config failed."""
