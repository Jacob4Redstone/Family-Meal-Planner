import time
import unittest
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from flask import Flask, session

import accounts


class AppleAuthTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = "test-session-secret"
        self.app.config.update(
            PUBLIC_BASE_URL="https://mealplanner.example",
            APPLE_CLIENT_ID="com.example.mealplanner",
            APPLE_TEAM_ID="TEAM123456",
            APPLE_KEY_ID="KEY1234567",
        )
        self.client_private_key = ec.generate_private_key(ec.SECP256R1())
        private_key_pem = self.client_private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")
        self.app.config["APPLE_PRIVATE_KEY"] = private_key_pem.replace("\n", "\\n")

    def test_client_secret_is_signed_with_apple_claims(self):
        settings = accounts._provider_settings("apple")

        client_secret = accounts._apple_client_secret(settings)

        claims = jwt.decode(
            client_secret,
            self.client_private_key.public_key(),
            algorithms=["ES256"],
            audience="https://appleid.apple.com",
        )
        self.assertEqual(claims["iss"], "TEAM123456")
        self.assertEqual(claims["sub"], "com.example.mealplanner")
        self.assertEqual(claims["exp"] - claims["iat"], 300)
        self.assertEqual(jwt.get_unverified_header(client_secret)["kid"], "KEY1234567")

    def test_start_uses_apple_query_response_without_pkce(self):
        with self.app.test_request_context("/api/auth/apple/start"):
            response = accounts.provider_start("apple")

            parsed = urlparse(response.location)
            params = parse_qs(parsed.query)
            self.assertEqual(parsed.netloc, "appleid.apple.com")
            self.assertEqual(params["response_type"], ["code"])
            self.assertEqual(params["response_mode"], ["query"])
            self.assertEqual(params["scope"], ["openid email"])
            self.assertTrue(session["_oauth_nonce"])
            self.assertNotIn("code_challenge", params)
            self.assertNotIn("_oauth_verifier", session)

    def test_exchange_verifies_apple_id_token_and_uses_client_secret(self):
        id_private_key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=2048,
        )
        with self.app.test_request_context("/api/auth/apple/callback"):
            nonce = "expected-nonce"
            session["_oauth_nonce"] = nonce
            now = int(time.time())
            id_token = jwt.encode(
                {
                    "iss": "https://appleid.apple.com",
                    "aud": "com.example.mealplanner",
                    "sub": "apple-subject",
                    "email": "person@example.com",
                    "email_verified": "true",
                    "iat": now,
                    "exp": now + 300,
                    "nonce": nonce,
                },
                id_private_key,
                algorithm="RS256",
            )
            with (
                patch.object(
                    accounts,
                    "_oauth_request",
                    return_value={"id_token": id_token},
                ) as oauth_request,
                patch.object(accounts, "PyJWKClient") as jwk_client,
            ):
                jwk_client.return_value.get_signing_key_from_jwt.return_value.key = (
                    id_private_key.public_key()
                )
                result = accounts._exchange_provider_code(
                    "apple",
                    accounts._provider_settings("apple"),
                    "authorization-code",
                    "unused-verifier",
                )

        args, _ = oauth_request.call_args
        self.assertEqual(args[0], "https://appleid.apple.com/auth/token")
        self.assertNotIn("code_verifier", args[1])
        self.assertTrue(args[1]["client_secret"])
        self.assertEqual(
            result,
            ("apple-subject", "person@example.com", True),
        )


if __name__ == "__main__":
    unittest.main()
