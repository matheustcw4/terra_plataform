# Pedido ao projeto dos pipelines: abrir o EC2 de aplicações para a plataforma

Para o projeto "Pipelines dlt": o template `terra-dados.yaml` da pilha `terra-dados`, aplicado por *change set*.

A plataforma vai para o EC2 de aplicações (`i-0a9e9953afcebbe89`, `SgAplicacoes`, `FuncaoAplicacoes`). O banco dela já
está no RDS: o banco `plataforma`, irmão do `dw`, criado em 16/12/2026. O lado da plataforma está na `main`:
- o compose do EC2, `docker-compose.ec2.yml`;
- os roteiros de `docker/ec2/`;
- o guia, `docs/04_DEPLOY_EC2.md`.

Falta só o que está abaixo, no template.

## O que muda

1. **`SgAplicacoes`: entrada nas portas 80 e 443, de qualquer origem.** Hoje o grupo não tem entrada nenhuma.
   - Na 443, o Caddy da plataforma serve o painel.
   - A 80 serve para o certificado do Let's Encrypt (o desafio HTTP) e para redirecionar para o HTTPS.
2. **`FuncaoAplicacoes`: ler o segredo da plataforma.** É uma política nova, ao lado da `gravar-planilhas`, com
   `secretsmanager:GetSecretValue` só em `terra-plataforma/*`.
   - O `docker/ec2/montar_segredos.sh` lê o segredo `terra-plataforma/producao` e monta o `.env.segredos` do compose.
     O segredo guarda as senhas dos logins da plataforma no RDS e a chave do JWT.
   - O prefixo é próprio de propósito: o EC2 dos pipelines lê `terra-dados/*` e não pode ver essas senhas.
   - O segredo usa a chave padrão do Secrets Manager (`aws/secretsmanager`), então não precisa de permissão no KMS.

```yaml
  SgAplicacoes:
    Properties:
      SecurityGroupIngress:
        - { IpProtocol: tcp, FromPort: 80, ToPort: 80, CidrIp: 0.0.0.0/0, Description: painel - certificado e redirecionamento }
        - { IpProtocol: tcp, FromPort: 443, ToPort: 443, CidrIp: 0.0.0.0/0, Description: painel }

  FuncaoAplicacoes:            # mais uma política, ao lado da gravar-planilhas
    Properties:
      Policies:
        - PolicyName: segredos-da-plataforma
          PolicyDocument:
            Version: "2012-10-17"
            Statement:
              - Effect: Allow
                Action: secretsmanager:GetSecretValue
                Resource: !Sub arn:aws:secretsmanager:${AWS::Region}:${AWS::AccountId}:secret:terra-plataforma/*
```

**Opcional, a decidir com o usuário:** um `s3:PutObject` em `backups/plataforma/*` do bucket das planilhas, para
copiar os backups diários do banco para fora do EC2 (guia, seção 7.2). Se ficar de fora agora, os backups ficam só no
disco do EC2 e nos backups automáticos do RDS.

## O que não muda

- O RDS e o grupo dele: a 5432 já aceita o `SgAplicacoes`, e nenhuma porta do RDS abre para fora.
- O EC2 dos pipelines e a função dele.
- A saída do EC2 de aplicações: ele já baixa pacotes e imagens, e o Session Manager já funciona nele.

## Como conferir depois do change set

- O grupo `SgAplicacoes` mostra a entrada nas portas 80 e 443.
- No EC2 de aplicações (pelo Session Manager), o comando abaixo devolve só o nome do segredo, sem o valor:

  ```bash
  aws secretsmanager get-secret-value --region us-east-2 --secret-id terra-plataforma/producao --query Name --output text
  ```

- O EC2 dos pipelines continua sem acesso: o mesmo comando, rodado nele, dá `AccessDenied`.
