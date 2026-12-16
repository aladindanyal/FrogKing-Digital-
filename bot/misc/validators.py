from decimal import Decimal
from typing import Optional, Annotated, Self
from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator
import re


class PaymentRequest(BaseModel):
    """Validate payment request data"""
    amount: Decimal = Field(..., gt=0, le=100000)
    currency: str = Field(..., min_length=3, max_length=3)
    provider: str = Field(..., pattern="^(telegram|stars|cryptopay|fiat)$")

    @field_validator('amount')
    @classmethod
    def validate_amount(cls, v: Decimal) -> Decimal:
        if v <= 0:
            raise ValueError('Amount must be positive')
        # Prevent too precise amounts (max 2 decimal places)
        if v.as_tuple().exponent < -2:
            raise ValueError('Amount can have maximum 2 decimal places')
        return v


class ItemPurchaseRequest(BaseModel):
    """Validate item purchase request"""
    item_name: Annotated[str, StringConstraints(min_length=1, max_length=100, strip_whitespace=True)]
    user_id: int = Field(..., gt=0)
    quantity: int = Field(1, gt=0, le=100)

    @field_validator('item_name')
    @classmethod
    def validate_item_name(cls, v: str) -> str:
        # Block control characters (0x00-0x1F, 0x7F)
        if re.search(r'[\x00-\x1f\x7f]', v):
            raise ValueError('Invalid characters in item name')
        return v


class UserDataUpdate(BaseModel):
    """Validate user data updates"""
    telegram_id: int = Field(..., gt=0)
    balance: Optional[Decimal] = Field(None, ge=0, le=1000000)

    # Removed role_id as it's not used in the current implementation

    @field_validator('balance')
    @classmethod
    def validate_balance(cls, v: Optional[Decimal]) -> Optional[Decimal]:
        if v is not None and v < 0:
            raise ValueError('Balance cannot be negative')
        return v


class CategoryRequest(BaseModel):
    """Validate category operations"""
    name: Annotated[str, StringConstraints(min_length=1, max_length=100, strip_whitespace=True)]

    def sanitize_name(self) -> str:
        """Sanitize the category name"""
        # Remove any HTML/script tags
        v = re.sub(r'<[^>]*>', '', self.name)
        # Remove multiple spaces
        v = re.sub(r'\s+', ' ', v)
        return v.strip()


class BroadcastMessage(BaseModel):
    """Validate broadcast message"""
    text: Annotated[str, StringConstraints(min_length=1, max_length=4096)]
    parse_mode: Optional[str] = Field("HTML", pattern="^(HTML|Markdown|MarkdownV2)$")

    @model_validator(mode='after')
    def validate_html_tags(self) -> Self:
        """Validate HTML tags after all fields are set"""
        if self.parse_mode == 'HTML':
            # Basic HTML validation - check for balanced tags
            allowed_tags = ['b', 'i', 'u', 's', 'code', 'pre', 'a']

            # Simple check for unclosed tags
            for tag in allowed_tags:
                open_count = self.text.count(f'<{tag}>')
                # Also check for tags with attributes
                open_with_attrs = self.text.count(f'<{tag} ')
                total_open = open_count + open_with_attrs
                close_count = self.text.count(f'</{tag}>')

                if total_open != close_count:
                    raise ValueError(f'Unbalanced HTML tag: {tag}')
        return self


class PromoCodeRequest(BaseModel):
    """Validate promo code input"""
    code: Annotated[str, StringConstraints(min_length=1, max_length=50, strip_whitespace=True)]

    @field_validator('code')
    @classmethod
    def validate_code(cls, v: str) -> str:
        v = v.upper().strip()
        if re.search(r'[^\w\-]', v):
            raise ValueError('Promo code can only contain letters, digits, and hyphens')
        return v


class ReviewRequest(BaseModel):
    """Validate review input"""
    rating: int = Field(..., ge=1, le=5)
    text: Optional[Annotated[str, StringConstraints(max_length=500)]] = None


class SearchQuery(BaseModel):
    """Validate search queries"""
    query: Annotated[str, StringConstraints(min_length=1, max_length=255, strip_whitespace=True)]
    limit: int = Field(10, ge=1, le=100)

    # Removed offset as it's not used in the current implementation

    def sanitize_query(self, v: str) -> str:
        """Sanitize the search query"""
        # Remove special characters that could break search
        v = re.sub(r'[^\w\s\-.]', '', v)
        return v.strip()


# Helper functions for validation
def validate_telegram_id(telegram_id) -> int:
    """Validate and convert telegram ID"""
    try:
        tid = int(telegram_id)
        if tid <= 0:
            raise ValueError("Telegram ID must be positive")
        if tid > 9999999999:  # Max reasonable telegram ID
            raise ValueError("Invalid telegram ID")
        return tid
    except (ValueError, TypeError) as e:
        raise ValueError(f"Invalid telegram ID: {e}")


def validate_money_amount(amount, min_amount: Decimal = Decimal("0.01"),
                          max_amount: Decimal = Decimal("1000000")) -> Decimal:
    """Validate money amount"""
    try:
        decimal_amount = Decimal(str(amount))

        if decimal_amount < min_amount:
            raise ValueError(f"Amount must be at least {min_amount}")
        if decimal_amount > max_amount:
            raise ValueError(f"Amount cannot exceed {max_amount}")

        # Round to 2 decimal places
        return decimal_amount.quantize(Decimal("0.01"))
    except Exception as e:
        raise ValueError(f"Invalid amount: {e}")


def sanitize_html(text: str) -> str:
    """Sanitize HTML for safe display"""
    # Escape dangerous characters
    text = text.replace('&', '&amp;')
    text = text.replace('<', '&lt;')
    text = text.replace('>', '&gt;')
    text = text.replace('"', '&quot;')
    text = text.replace("'", '&#39;')

    # Allow only safe tags back
    safe_tags = {
        '&lt;b&gt;': '<b>', '&lt;/b&gt;': '</b>',
        '&lt;i&gt;': '<i>', '&lt;/i&gt;': '</i>',
        '&lt;u&gt;': '<u>', '&lt;/u&gt;': '</u>',
        '&lt;code&gt;': '<code>', '&lt;/code&gt;': '</code>',
    }

    for escaped, original in safe_tags.items():
        text = text.replace(escaped, original)

    return text


_FORBIDDEN_OUTBOUND_HEADERS = frozenset(
    {
        "host",
        "cookie",
        "content-length",
        "transfer-encoding",
        "connection",
        "upgrade",
        "proxy-authorization",
        "te",
        "trailer",
        "keep-alive",
    }
)


def validate_outbound_auth_header(header_name: str) -> str:
    """Validate an admin-supplied outbound HTTP auth header name (prevents header injection / smuggling)."""
    clean = (header_name or "").strip()
    if not clean or len(clean) > 64 or not re.fullmatch(r"[A-Za-z0-9-]+", clean):
        raise ValueError("Invalid auth header name: only letters, digits, and hyphens are allowed.")
    if clean.lower() in _FORBIDDEN_OUTBOUND_HEADERS:
        raise ValueError(f"Header '{clean}' is not permitted as an API auth header.")
    return clean


def _is_unsafe_ip(ip_obj) -> bool:
    """Return True if an IPv4/IPv6 address is loopback, private, link-local, multicast, reserved, or unspecified."""
    import ipaddress

    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def validate_safe_outbound_url(url: str, *, require_dns_resolution: bool = True) -> str:
    """Validate an outbound HTTPS URL against SSRF (private, loopback, link-local, metadata, and reserved IPs).

    Enforces ``https://`` only, blocks credentials in URLs, blocks local/metadata hostnames,
    validates literal IPs immediately, and resolves DNS via ``socket.getaddrinfo`` to reject
    any host resolving to non-global IP space.
    """
    import ipaddress
    import socket
    from urllib.parse import urlparse

    clean = (url or "").strip()
    if not clean:
        raise ValueError("URL is required.")

    parsed = urlparse(clean)
    if parsed.scheme.lower() != "https":
        raise ValueError("Only https:// URLs are allowed for external integrations.")
    if parsed.username or parsed.password:
        raise ValueError("Embedded credentials in URLs are not allowed.")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("URL must include a valid hostname.")

    if host in {"localhost", "metadata.google.internal", "metadata"} or host.endswith(
        (".localhost", ".local", ".internal", ".home.arpa")
    ):
        raise ValueError("Local or internal hostnames are not allowed.")

    # Reject literal IPv4/IPv6 addresses (including IPv4-mapped IPv6) if non-global
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_unsafe_ip(literal_ip):
            raise ValueError("Private, loopback, link-local, or reserved IP addresses are not allowed.")
        return clean

    # Reject alternate numeric/hex/octal IPv4 notations (e.g. 2130706433, 0x7f000001, 0177.0.0.1)
    try:
        packed = socket.inet_aton(host)
        alt_ip = ipaddress.IPv4Address(packed)
        if _is_unsafe_ip(alt_ip):
            raise ValueError("Private, loopback, link-local, or reserved IP addresses are not allowed.")
        return clean
    except OSError:
        pass

    port = parsed.port or 443
    try:
        addr_infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        if require_dns_resolution:
            raise ValueError(f"Could not resolve hostname '{host}': {exc}") from exc
        return clean

    if not addr_infos and require_dns_resolution:
        raise ValueError(f"Hostname '{host}' resolved to no IP addresses.")

    for _family, _type, _proto, _canonname, sockaddr in addr_infos:
        ip_str = sockaddr[0]
        try:
            resolved_ip = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise ValueError(f"Invalid resolved IP '{ip_str}'") from exc
        if _is_unsafe_ip(resolved_ip):
            raise ValueError("Target hostname resolves to a private, loopback, link-local, or reserved IP address.")

    return clean
