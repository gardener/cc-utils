# SPDX-FileCopyrightText: Contributors to the Gardener project
#
# SPDX-License-Identifier: Apache-2.0


import base64
import json
import logging

import dacite

import ci.log
import oci.auth as oa
import oci.model as om
import oci.util

import model.base


ci.log.configure_default_logging()
logger = logging.getLogger(__name__)


class ContainerRegistryConfig(model.base.NamedModelElement, model.base.ModelDefaultsMixin):
    '''
    Not intended to be instantiated by users of this module
    '''
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_defaults(self.raw)

    def _defaults_dict(self):
        return {
            'privileges': oa.Privileges.READONLY.value,
        }

    def _optional_attributes(self):
        return {
            'image_reference_prefixes',
            'host',
            'email',
            'api_base_url',
            'registry_type',
            'rotation_cfg',
            'access_key_id',
            'region',
            'object_id',
            'tenant_id',
        }

    def _required_attributes(self):
        return {
            'username',
            'password',
        }

    def validate(self):
        super().validate()
        if (
            self.rotation_cfg()
            and self.registry_type() not in (
                om.OciRegistryType.AWS,
                om.OciRegistryType.GAR,
                om.OciRegistryType.GCR,
            )
        ):
            raise model.base.ModelValidationError(
                f'rotation_cfg not allowed for {self.registry_type()=}'
            )

    def client_email(self) -> str:
        return json.loads(self.password())['client_email']

    def private_key_id(self) -> str:
        return json.loads(self.password())['private_key_id']

    def registry_type(self) -> om.OciRegistryType:
        try:
            return om.OciRegistryType(self.raw.get('registry_type'))
        except ValueError:
            return om.OciRegistryType.UNKNOWN

    def api_base_url(self) -> str | None:
        return self.raw.get('api_base_url')

    def rotation_cfg(self) -> model.base.CfgElementReference | None:
        '''
        used to specify cfg-element to use for cross-rotation
        '''
        raw = self.raw.get('rotation_cfg')
        if raw:
            return dacite.from_dict(
                data_class=model.base.CfgElementReference,
                data=raw,
            )

        return None

    def credentials(self):
        if self.registry_type() is om.OciRegistryType.AWS:
            return AwsCredentials(self.raw)
        elif self.registry_type() is om.OciRegistryType.AZURE:
            return AzureCredentials(self.raw)

        # XXX use GcrCredentials as a fallback as it was always the default
        return GcrCredentials(self.raw)

    def has_service_account_credentials(self) -> bool:
        return GcrCredentials(self.raw).has_service_account_credentials()

    def as_docker_auths(self) -> dict:
        '''
        returns a representation of the credentials from this registry-cfg as "docker-auths",
        which can be used to populate a docker-cfg file ($HOME/.docker/config.json) below the
        `auths` attr
        '''
        auth_str = f'{self.credentials().username()}:{self.credentials().passwd()}'
        auth_str = base64.b64encode(auth_str.encode('utf-8')).decode('utf-8')

        hostnames = set()
        for image_prefix in self.image_reference_prefixes():
            # only host-only prefixes are emitted as whole-host docker auths; widening a
            # path-scoped prefix (e.g. eu.gcr.io/team) to the bare host would hand the
            # credential to every repository on that host
            netloc, path_segments = oci.util._netloc_and_path_segments(
                image_prefix,
                is_prefix=True,
            )
            if path_segments:
                logger.warning(
                    f'not emitting a docker-auth for path-scoped prefix {image_prefix!r} of cfg '
                    f'{self.name()!r}: docker-cfg credentials are per-host and widening a '
                    f'path-scoped prefix to the whole host would over-share the credential. '
                    f'Consumers that relied on this must authenticate explicitly '
                    f'(e.g. `docker login {netloc}`).'
                )
                continue
            hostnames.add(netloc)

        auths = {
            host: {'auth': auth_str} for host in hostnames
        }

        # ugly workaround for docker-hub, see:
        # https://github.com/GoogleContainerTools/kaniko/issues/1209
        # -> if there is a cfg for "docker-hub", implicitly patch-in the v1-flavoured cfg
        if not (docker_v1_prefix := 'https://index.docker.io/v1/') in auths:
            # try both w/ slash and w/o slash suffix
            def auth_for_prefix(prefix):
                if v := auths.get(prefix, None):
                    return v
                return auths.get(prefix + '/', None)

            for candidate in 'registry-1.docker.io', 'docker.io', 'index.docker.io':
                if auth_cfg := auth_for_prefix(prefix=candidate):
                    auths[docker_v1_prefix] = auth_cfg
                    break # use first (we have no way of knowing which one would be better..)

        logger.info(f'using cfg {self.name()=} for prefixes {list(auths.keys())}')

        return auths

    def privileges(self) -> oa.Privileges:
        return oa.Privileges(self.raw['privileges'])

    def image_reference_prefixes(self) -> list[str]:
        prefixes = self.raw.get('image_reference_prefixes', [])
        if isinstance(prefixes, str):
            return [prefixes]
        return prefixes

    def image_ref_matches(
        self,
        image_reference: str,
        privileges: oa.Privileges=None,
    ) -> bool:
        '''
        returns a boolean indicating whether a given container image reference matches any
        configured image reference prefixes (thus indicating this cfg might be adequate for
        retrieving or deploying the given container image using this cfg).

        If no image reference prefixes are configured, `False` is returned.
        '''
        prefixes = self.image_reference_prefixes()
        if not prefixes:
            return False
        if privileges:
            # if privileges were specified, ours must be "great enough" (greater means more privs)
            if self.privileges() < privileges:
                return False

        for prefix in prefixes:
            if oci.util.image_reference_matches_prefix(image_reference, prefix):
                return True
        return False


class AwsCredentials(model.base.BasicCredentials):
    def _required_attributes(self):
        return {
            'access_key_id',
            'region',
        }

    def secret_access_key(self) -> str:
        return self.passwd()

    def access_key_id(self) -> str:
        return self.raw['access_key_id']

    def region(self) -> str:
        return self.raw['region']


class AzureCredentials(model.base.BasicCredentials):
    def _required_attributes(self):
        return {
            'object_id',
            'tenant_id',
        }

    def client_id(self) -> str:
        return self.username()

    def client_secret(self) -> str:
        return self.passwd()

    def object_id(self) -> str:
        return self.raw['object_id']

    def tenant_id(self) -> str:
        return self.raw['tenant_id']


class GcrCredentials(model.base.BasicCredentials):
    '''
    Not intended to be instantiated by users of this module
    '''
    def _optional_attributes(self):
        return {
            'email',
            'host',
            'image_reference_prefixes',
        }

    def email(self):
        # used by KubernetesSecretsHelper's create_gcr_secret
        return self.raw.get('email')

    def host(self):
        # used in lss
        return self.raw.get('host')

    def has_service_account_credentials(self):
        '''
        heuristically (aka HACKY!!!) guesses whether the configured passwd _could_ be a
        GCP Service Account document
        '''
        try:
            json.loads(self.passwd())
            return True
        except json.decoder.JSONDecodeError:
            return False


def find_config(
    image_reference: str | om.OciImageReference,
    privileges:oa.Privileges=None,
    _normalised_image_reference=False,
    cfg_factory=None,
) -> ContainerRegistryConfig | None:
    image_reference = str(image_reference)
    if not cfg_factory:
        raise ValueError('cfg_factory is required')

    if isinstance(image_reference, om.OciImageReference):
        image_reference = image_reference.normalised_image_reference()
        _normalised_image_reference = True

    matching_cfgs = sorted((
        cfg for cfg in
        cfg_factory._cfg_elements('container_registry')
        if cfg.image_ref_matches(image_reference, privileges=privileges)
        ),
        key=lambda c:c.privileges(),
    )

    if not matching_cfgs:
        # finally give up - did not match anything, even after normalisation
        if _normalised_image_reference:
            return None
        else:
            return find_config(
                image_reference=oci.util.normalise_image_reference(image_reference=image_reference),
                privileges=privileges,
                _normalised_image_reference=True,
                cfg_factory=cfg_factory,
            )

    # return first match (because they are sorted, this will be the one with least privileges)
    registry_cfg = matching_cfgs[0]

    return registry_cfg
