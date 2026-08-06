#pragma once

#include <string_view>

namespace determinism_lab {

// Strict dotted-decimal IPv4 validation for hardware identities supplied at the CLI boundary.
// This deliberately avoids DNS and resolver shorthand: a benchmark must identify the bridge
// that was announced/registered rather than resolve a mutable name or accept `127.1`-style input.
inline bool valid_ipv4_address(std::string_view value)
{
    int segments = 0;
    int digits = 0;
    int octet = 0;
    for (char c : value) {
        if (c == '.') {
            if (digits == 0 || ++segments > 3) {
                return false;
            }
            digits = 0;
            octet = 0;
            continue;
        }
        if (c < '0' || c > '9' || digits == 3) {
            return false;
        }
        octet = octet * 10 + (c - '0');
        ++digits;
        if (octet > 255) {
            return false;
        }
    }
    return segments == 3 && digits > 0;
}

} // namespace determinism_lab
