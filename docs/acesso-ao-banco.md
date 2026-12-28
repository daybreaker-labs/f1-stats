# Acesso ao banco de dados do F1 Stats

Este guia mostra como conectar um cliente SQL do seu computador ao banco de produção do F1 Stats.

O banco não tem endereço público. O `cloudflared`, um programa da Cloudflare, abre uma porta no seu computador e leva a conexão até ele. Você confirma quem é com um código enviado por e-mail e não precisa ter conta na Cloudflare.

## Antes de começar

Você precisa de:

- um e-mail liberado pelo Vitor, que recebe o código de acesso;
- seu usuário e sua senha do MySQL, enviados pelo Vitor em particular;
- um cliente SQL, como o [DBeaver Community](https://dbeaver.io/download/), que é gratuito e funciona em Windows, macOS e Linux.

## 1. Instale o `cloudflared`

Faça isso só uma vez.

**Windows**, no PowerShell:

```powershell
winget install --id Cloudflare.cloudflared
```

**macOS**, com o [Homebrew](https://brew.sh/):

```sh
brew install cloudflared
```

**Linux** (Debian ou Ubuntu, 64 bits):

```sh
curl -LO https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
sudo dpkg -i cloudflared-linux-amd64.deb
```

Para outros sistemas, ou se preferir baixar o instalador, use a [página de downloads da Cloudflare](https://developers.cloudflare.com/tunnel/downloads/).

Feche o terminal, abra outro e confira a instalação:

```sh
cloudflared --version
```

## 2. Entre com o seu e-mail

```sh
cloudflared access login --quiet https://f1-db.daybreaker.cloud
```

O navegador abre uma página da Cloudflare:

1. Digite o e-mail liberado e clique em **Send login code**.
2. Informe o código que chegar e clique em **Verify**. Ele vale por 10 minutos.
3. Confira se a página mostra `f1-db.daybreaker.cloud` e clique em **Approve**.

Quando aparecer **Success!**, pode fechar a página.

O login dura 24 horas. Depois disso, repita este passo.

## 3. Abra o túnel

```sh
cloudflared access tcp --hostname f1-db.daybreaker.cloud --url 127.0.0.1:3307
```

Deixe esse terminal aberto enquanto usar o banco. Para encerrar, aperte `Ctrl+C`.

## 4. Configure o cliente SQL

Crie uma conexão **MySQL** com estes dados:

| Campo | Valor |
| --- | --- |
| Host | `127.0.0.1` |
| Porta | `3307` |
| Banco | `f1_2022` |
| Usuário e senha | os que você recebeu |
| SSL | obrigatório, sem verificar o certificado |

No DBeaver, abra a aba **SSL** da conexão, marque **Use SSL** e **Require SSL** e desmarque **Verify server certificate**. O certificado do banco não traz um nome que o cliente consiga conferir.

Para testar, rode:

```sql
SELECT COUNT(*) FROM corridas;
```

## No dia a dia

1. Se o login tiver vencido, faça o passo 2.
2. Rode o comando do passo 3.
3. Abra a conexão no cliente SQL.

## Cuidados

Este é o banco de produção: o que você altera aparece no site na hora.

- Você pode consultar, inserir, alterar e apagar linhas. Mudanças de estrutura, como criar tabelas ou colunas, continuam nas migrations do projeto.
- Antes de um `UPDATE` ou `DELETE`, rode um `SELECT` com o mesmo `WHERE` e confira as linhas.
- Prefira o modo de commit manual do cliente, para poder desfazer com `ROLLBACK` antes de confirmar.
- O backup é diário, às 03:30 UTC. Restaurar um backup perde o que mudou depois dele.
- O banco guarda e-mails e hashes de senha dos usuários do site. Não compartilhe exportações.

## Problemas comuns

| O que aparece | O que fazer |
| --- | --- |
| `cloudflared` não é reconhecido como comando | Abra um terminal novo. Se continuar, reinstale pela [página de downloads](https://developers.cloudflare.com/tunnel/downloads/). |
| O código não chega | Confira o spam e se digitou o e-mail liberado. A página diz que enviou o código mesmo quando o e-mail não tem acesso. |
| O cliente não conecta em `127.0.0.1:3307` | Veja se o terminal do passo 3 continua aberto. |
| A página de login abre sozinha ou o cliente fica esperando até dar erro | O login venceu. Encerre o túnel com `Ctrl+C`, repita o passo 2 e abra o túnel de novo. |
| `address already in use` | Outro programa usa a porta. Troque `3307` por `3308` no comando e no cliente SQL. |
| `Access denied for user` | Confira usuário, senha e se o SSL está ativado. O banco recusa conexões sem SSL. |

Se nada disso resolver, mande para o Vitor a mensagem de erro, sem a sua senha.
