"""Client certificates (mutual TLS) between your own devices and CloudFront.

CloudFront asks every browser for a certificate from your own CA and checks it. ``/cert-check``
tells the device what arrived and whether it is on the approved list. With
``require_client_certificate`` a CloudFront Function also refuses every device that is not on the
list, on every path except ``/cert-check``.

The TLS mode stays ``optional`` even then: ``required`` would drop the connection of a device
without a certificate, with a browser error and no page that says why. ``required_by_tls`` picks
``required`` anyway, for a console without a sign-in: a second lock that does not depend on headers.

aws-cdk-lib has only L1 support for viewer mTLS, hence the property override.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import aws_cdk as cdk
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_s3_assets as s3_assets
from constructs import Construct

CERT_CHECK_PATH = "/cert-check"

#: A CloudFront Function sees these only when a policy of the behavior lists them.
GATE_HEADERS = ["CloudFront-Viewer-Cert-Present", "CloudFront-Viewer-Cert-Sha256"]
CHECK_HEADERS = [*GATE_HEADERS, "CloudFront-Viewer-Cert-Subject", "CloudFront-Viewer-TLS"]

# CloudFront sends the fingerprint as URL-safe base64, although its docs show hex. openssl and the
# settings use hex, so convert to that.
#
# CloudFront has already checked the certificate against the CA, so approved() only asks whether
# this device is still welcome. Present must be exactly "1": that is CloudFront's word, while a
# fingerprint alone could be a header someone typed.
_APPROVED = """
var APPROVED = %s;
function toHex(sha256) {
  var plain = sha256.replace(/:/g, '').toLowerCase();
  if (/^[0-9a-f]{64}$/.test(plain)) return plain;
  var text = sha256.replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, '');
  if (!/^[A-Za-z0-9_-]{43}$/.test(text)) return '';
  var alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_';
  var bits = 0, count = 0, hex = '';
  for (var i = 0; i < text.length; i++) {
    bits = (bits << 6) | alphabet.indexOf(text.charAt(i));
    count += 6;
    while (count >= 4) {
      count -= 4;
      hex += ((bits >> count) & 15).toString(16);
    }
    bits &= (1 << count) - 1;
  }
  return hex.substring(0, 64);
}
function approved(request) {
  var present = request.headers['cloudfront-viewer-cert-present'];
  var sha256 = request.headers['cloudfront-viewer-cert-sha256'];
  if (!present || present.multiValue || present.value !== '1') return false;
  if (!sha256 || sha256.multiValue) return false;
  return APPROVED.indexOf(toHex(sha256.value)) !== -1;
}
function text(status, description, body) {
  return {
    statusCode: status,
    statusDescription: description,
    headers: {
      'content-type': { value: 'text/plain; charset=utf-8' },
      'cache-control': { value: 'no-store' }
    },
    body: body + '\\n'
  };
}
"""

_CHECK = """
function handler(event) {
  var headers = event.request.headers;
  function value(name) {
    return headers[name] ? headers[name].value : 'unknown';
  }
  var sha256 = value('cloudfront-viewer-cert-sha256');
  var present = value('cloudfront-viewer-cert-present');
  var lines;
  if (present === '1') {
    lines = [
      approved(event.request)
        ? 'Certificate received. This device is approved.'
        : 'Certificate received, but this device is not approved.',
      'Device: ' + value('cloudfront-viewer-cert-subject'),
      'Fingerprint: ' + (toHex(sha256) || sha256)
    ];
  } else if (present === '0') {
    lines = ['No certificate received.'];
  } else {
    lines = ['CloudFront did not say whether a certificate was sent.'];
  }
  lines.push(%s);
  lines.push('Connection: ' + value('cloudfront-viewer-tls'));
  return text(200, 'OK', lines.join('\\n'));
}
"""

_REQUIRE = """
function handler(event) {
  if (approved(event.request)) return event.request;
  return text(403, 'Forbidden', 'This device has no approved certificate. See /cert-check.');
}
"""


def _approved(fingerprints: Sequence[str]) -> str:
    return _APPROVED % json.dumps(sorted(set(fingerprints)))


def check_function(fingerprints: Sequence[str], *, required: bool) -> str:
    """The code behind ``/cert-check``."""
    blocking = "on, only approved devices get in" if required else "off, every device gets in"
    return _approved(fingerprints) + _CHECK % json.dumps(f"Blocking: {blocking}.")


def require_function(fingerprints: Sequence[str]) -> str:
    """Refuses every device that is not on the list."""
    return _approved(fingerprints) + _REQUIRE


class ClientCertificates(Construct):
    """The trust store, the check page and, with ``required``, the lock."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        ca_file: str,
        approved: Sequence[str],
        required: bool,
        required_by_tls: bool = False,
    ) -> None:
        super().__init__(scope, construct_id)
        if required and not approved:
            raise ValueError("no approved certificate: requiring one would lock everyone out")
        self.required = required
        self._tls_mode = "required" if required_by_tls else "optional"
        # AWS asks for HTTPS only on every behavior of a distribution with mutual TLS
        self.protocol = (
            cloudfront.ViewerProtocolPolicy.HTTPS_ONLY
            if required_by_tls
            else cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS
        )

        stack = cdk.Stack.of(self)
        bundle = s3_assets.Asset(self, "CaBundle", path=ca_file)
        self._trust_store = cloudfront.CfnTrustStore(
            self,
            "TrustStore",
            name=f"{stack.stack_name}-devices",
            ca_certificates_bundle_source=cloudfront.CfnTrustStore.CaCertificatesBundleSourceProperty(
                ca_certificates_bundle_s3_location=(
                    cloudfront.CfnTrustStore.CaCertificatesBundleS3LocationProperty(
                        bucket=bundle.s3_bucket_name,
                        key=bundle.s3_object_key,
                        region=stack.region,
                    )
                )
            ),
        )
        self._headers = cloudfront.OriginRequestPolicy(
            self,
            "CertHeaders",
            header_behavior=cloudfront.OriginRequestHeaderBehavior.allow_list(*CHECK_HEADERS),
        )
        self._check = self._function("Check", check_function(approved, required=required))
        if not required:
            return
        self._require = self._function("Require", require_function(approved))
        # The API's origin request policy forwards every viewer header, and that kind cannot add
        # CloudFront's own. A cache policy can, but not one with caching disabled. So: nothing is
        # cached unless a response asks for it (the API says no-store), and even then for one
        # second and per caller.
        self._api_cache = cloudfront.CachePolicy(
            self,
            "ApiWithCert",
            min_ttl=cdk.Duration.seconds(0),
            default_ttl=cdk.Duration.seconds(0),
            max_ttl=cdk.Duration.seconds(1),
            header_behavior=cloudfront.CacheHeaderBehavior.allow_list("Authorization", *GATE_HEADERS),
            query_string_behavior=cloudfront.CacheQueryStringBehavior.all(),
            cookie_behavior=cloudfront.CacheCookieBehavior.all(),
        )

    def _function(self, construct_id: str, code: str) -> cloudfront.Function:
        return cloudfront.Function(
            self,
            construct_id,
            code=cloudfront.FunctionCode.from_inline(code),
            runtime=cloudfront.FunctionRuntime.JS_2_0,
        )

    @staticmethod
    def _on_request(function: cloudfront.Function) -> list[cloudfront.FunctionAssociation]:
        return [
            cloudfront.FunctionAssociation(
                function=function, event_type=cloudfront.FunctionEventType.VIEWER_REQUEST
            )
        ]

    def site_options(self) -> dict:
        """What the static files' behavior adds to refuse unapproved devices."""
        if not self.required:
            return {}
        return {
            "origin_request_policy": self._headers,
            "function_associations": self._on_request(self._require),
        }

    def api_options(self) -> dict:
        """The same for the API's behavior. It replaces the cache policy."""
        if not self.required:
            return {}
        return {
            "cache_policy": self._api_cache,
            "function_associations": self._on_request(self._require),
        }

    def add_to(
        self,
        distribution: cloudfront.Distribution,
        origin: cloudfront.IOrigin,
        response_headers: cloudfront.IResponseHeadersPolicy,
    ) -> None:
        """Ask viewers for a certificate and add the check page, which never reaches ``origin``."""
        distribution.add_behavior(
            CERT_CHECK_PATH,
            origin,
            viewer_protocol_policy=self.protocol,
            cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
            origin_request_policy=self._headers,
            response_headers_policy=response_headers,
            function_associations=self._on_request(self._check),
        )
        cfn = distribution.node.default_child
        assert isinstance(cfn, cloudfront.CfnDistribution)
        cfn.add_property_override(
            "DistributionConfig.ViewerMtlsConfig",
            {
                "Mode": self._tls_mode,
                "TrustStoreConfig": {
                    "TrustStoreId": self._trust_store.attr_id,
                    # lets a browser offer only the matching certificate
                    "AdvertiseTrustStoreCaNames": True,
                },
            },
        )
