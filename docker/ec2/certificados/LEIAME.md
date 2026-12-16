# Certificado do RDS

O compose do EC2 confere o certificado do RDS (`PGSSLMODE=verify-full`). O pacote de certificados da AWS fica aqui,
baixado no próprio EC2 (o git ignora o `.pem`):

```bash
curl -fsSo docker/ec2/certificados/rds-global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
```
