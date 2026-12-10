from django.contrib.auth.hashers import PBKDF2PasswordHasher


class FastPBKDF2PasswordHasher(PBKDF2PasswordHasher):
    """
    Tuned PBKDF2-SHA256 hasher (150,000 iterations) to keep login latency
    under 1s on constrained CPU instances while maintaining strong hashing.
    """

    iterations = 150_000
