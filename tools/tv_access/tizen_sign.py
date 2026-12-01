#!/usr/bin/env python3
"""Sign Tizen .wgt/.tpk archives offline with user-supplied author/distributor .p12 certs.

Uses OpenSSL and Python's standard library only. Passwords are supplied via
environment variables or an explicit password file, never logged or persisted.
"""
import base64
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import urllib.parse
import zipfile


def _digest_b64(data):
    return base64.b64encode(hashlib.sha512(data).digest()).decode('ascii')


def _canonical_prop(sid, role, literal=False):
    ns = '' if literal else ' xmlns="http://www.w3.org/2000/09/xmldsig#"'
    return (
        f'<Object{ns} Id="prop">'
        '<SignatureProperties xmlns:dsp="http://www.w3.org/2009/xmldsig-properties">'
        f'<SignatureProperty Id="profile" Target="#{sid}">'
        '<dsp:Profile URI="http://www.w3.org/ns/widgets-digsig#profile"></dsp:Profile>'
        '</SignatureProperty>'
        f'<SignatureProperty Id="role" Target="#{sid}">'
        f'<dsp:Role URI="http://www.w3.org/ns/widgets-digsig#{role}"></dsp:Role>'
        '</SignatureProperty>'
        f'<SignatureProperty Id="identifier" Target="#{sid}">'
        '<dsp:Identifier></dsp:Identifier>'
        '</SignatureProperty>'
        '</SignatureProperties></Object>'
    )


def _signed_info(files, prop_digest):
    refs = []
    for name, data in files:
        uri = urllib.parse.quote(name, safe='/@._-+~')
        refs.append(
            f'<Reference URI="{uri}">'
            '<DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha512"></DigestMethod>'
            f'<DigestValue>{_digest_b64(data)}</DigestValue>'
            '</Reference>'
        )
    refs.append(
        '<Reference URI="#prop">'
        '<Transforms><Transform Algorithm="http://www.w3.org/2006/12/xml-c14n11"></Transform></Transforms>'
        '<DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha512"></DigestMethod>'
        f'<DigestValue>{prop_digest}</DigestValue>'
        '</Reference>'
    )
    return (
        '<SignedInfo xmlns="http://www.w3.org/2000/09/xmldsig#">'
        '<CanonicalizationMethod Algorithm="http://www.w3.org/2001/10/xml-exc-c14n#"></CanonicalizationMethod>'
        '<SignatureMethod Algorithm="http://www.w3.org/2001/04/xmldsig-more#rsa-sha512"></SignatureMethod>'
        + ''.join(refs)
        + '</SignedInfo>'
    ).encode('utf-8')


def _p12_blocks(p12_path, password):
    env = os.environ.copy()
    env['_TIZEN_P12_PW'] = password
    result = subprocess.run(
        ['openssl', 'pkcs12', '-in', str(p12_path), '-passin', 'env:_TIZEN_P12_PW', '-nodes', '-nomacver'],
        capture_output=True,
        env=env,
    )
    if result.returncode != 0:
        raise RuntimeError(f'Cannot unlock {Path(p12_path).name} with provided password')
    text = result.stdout.decode('utf-8', errors='replace')
    blocks = re.findall(r'-----BEGIN [A-Z ]+-----.*?-----END [A-Z ]+-----', text, re.S)
    keys = [b for b in blocks if 'PRIVATE KEY' in b.splitlines()[0]]
    certs = [b for b in blocks if 'CERTIFICATE' in b.splitlines()[0]][:2]
    if not keys or not certs:
        raise RuntimeError(f'{Path(p12_path).name} has no private key or certificate')
    return keys[0], certs


def _sign_xml(files, sid, role, p12_path, password, work_dir):
    prop_digest = _digest_b64(_canonical_prop(sid, role).encode('utf-8'))
    info = _signed_info(files, prop_digest)
    key, certs = _p12_blocks(p12_path, password)
    key_file = Path(work_dir) / f'{role}.pem'
    with os.fdopen(os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as fh:
        fh.write(key)
    try:
        sig_bytes = subprocess.run(
            ['openssl', 'dgst', '-sha512', '-sign', str(key_file)],
            input=info,
            capture_output=True,
            check=True,
        ).stdout
    finally:
        try:
            key_file.unlink()
        except OSError:
            pass
    cert_xml = ''.join(
        '<X509Certificate>\n'
        + '\n'.join(line for line in cert.splitlines() if '-----' not in line)
        + '\n</X509Certificate>'
        for cert in certs
    )
    return (
        f'<Signature Id="{sid}" xmlns="http://www.w3.org/2000/09/xmldsig#">'
        + info.decode('utf-8')
        + f'<SignatureValue>{base64.b64encode(sig_bytes).decode("ascii")}</SignatureValue>'
        + f'<KeyInfo><X509Data>{cert_xml}</X509Data></KeyInfo>'
        + _canonical_prop(sid, role, literal=True)
        + '</Signature>'
    ).encode('utf-8')


def sign_archive(input_path, output_path, author_p12, distributor_p12, author_password, distributor_password=None):
    """Re-sign a .wgt or .tpk archive with author and distributor certificates."""
    if distributor_password is None:
        distributor_password = author_password
    input_path = Path(input_path)
    output_path = Path(output_path)
    files = []
    with zipfile.ZipFile(input_path, 'r') as zin:
        for info in sorted(zin.infolist(), key=lambda i: i.filename):
            if info.is_dir():
                continue
            name = info.filename
            if name == 'author-signature.xml' or re.fullmatch(r'signature\d+\.xml', name):
                continue
            files.append((name, zin.read(info)))
    if not files:
        raise ValueError(f'Empty package archive: {input_path}')
    with tempfile.TemporaryDirectory(prefix='tizen-sign-') as work:
        author_xml = _sign_xml(files, 'AuthorSignature', 'role-author', author_p12, author_password, work)
        dist_entries = [('author-signature.xml', author_xml)] + files
        dist_xml = _sign_xml(
            dist_entries, 'DistributorSignature', 'role-distributor', distributor_p12, distributor_password, work
        )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    partial = output_path.with_suffix(output_path.suffix + '.part')
    try:
        with zipfile.ZipFile(partial, 'w', zipfile.ZIP_DEFLATED) as zout:
            for name, data in files:
                zout.writestr(name, data)
            zout.writestr('author-signature.xml', author_xml)
            zout.writestr('signature1.xml', dist_xml)
        os.replace(partial, output_path)
    except BaseException:
        try:
            partial.unlink()
        except OSError:
            pass
        raise
    return output_path
