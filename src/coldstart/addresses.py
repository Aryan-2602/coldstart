"""Email address helpers shared by intake and the new-email sender."""

FREE_MAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com",
             "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com"}


def domain(addr):
    return addr.rsplit("@", 1)[-1].strip().lower()


def norm(addr):
    """Dot- and +tag-insensitive form for duplicate checks: j.doe+x@X.com -> jdoe@x.com."""
    local, _, dom = addr.strip().lower().rpartition("@")
    return f"{local.split('+')[0].replace('.', '')}@{dom}"


def is_free(addr_or_domain):
    return domain(addr_or_domain) in FREE_MAIL
