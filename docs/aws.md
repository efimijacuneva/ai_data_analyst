# AWS Deployment

> **Status:** **Proposed** design (Phase 0). Nothing will be created in AWS until Phase 12,
> and only after explicit approval from the project owner. Terraform follows in Phase 14.

## 1. Constraints

- Simple enough for one engineer to understand, operate and explain.
- Production-like: private storage, least-privilege IAM, no long-lived keys, centralised logs,
  reproducible infrastructure.
- Low cost for a portfolio deployment. It can be destroyed and recreated with Terraform.

## 2. Proposed topology: a single EC2 host running Docker Compose

```mermaid
flowchart TB
    user([User]) -->|HTTPS 443| eip[Elastic IP]

    subgraph aws["AWS account / region"]
        subgraph vpc[VPC]
            subgraph pub[Public subnet]
                subgraph ec2["EC2 instance (Amazon Linux 2023, Docker)"]
                    proxy["Reverse proxy<br/>TLS termination"]
                    fe[frontend]
                    api[backend API]
                    wk[celery worker]
                    rd[(redis)]
                    pg[(postgres<br/>on encrypted EBS)]
                    mlf[mlflow]
                end
            end
        end
        s3[("S3 bucket (private, encrypted, versioned)<br/>datasets, artifacts, models, reports")]
        ecr[(ECR<br/>backend and frontend images)]
        cw[CloudWatch Logs]
        ssm["SSM Parameter Store<br/>JWT secret, LLM key, DB password"]
        role["IAM instance role<br/>least privilege"]
    end

    gha[GitHub Actions] -->|OIDC AssumeRole| ecr
    gha -->|SSM SendCommand: deploy tag| ec2
    eip --> proxy --> fe & api
    api & wk --> s3
    api & wk -.->|awslogs driver| cw
    ec2 -->|pull images| ecr
    ec2 -->|read secrets at start| ssm
    role -.attached.-> ec2
    llm{{LLM provider API}}
    wk --> llm
```

- **Access:** SSM Session Manager, with no SSH port open and no key pairs.
- **Security group:** inbound 443 (and 80 for the redirect) only.
- **Secrets:** SSM Parameter Store `SecureString` values, read at container start through the instance role.
- **IAM instance role (least privilege):**
  - `s3:GetObject/PutObject/DeleteObject` on `arn:aws:s3:::{bucket}/*` and `s3:ListBucket` on that bucket only
  - `ecr:GetAuthorizationToken` + pull actions on the two repositories
  - `logs:CreateLogStream/PutLogEvents` on the app log groups
  - `ssm:GetParameters` on `/ai-data-analyst/*`, plus the `AmazonSSMManagedInstanceCore` managed policy

### Why not ECS/Fargate + RDS + ElastiCache from day one?

That is the "textbook" production setup, and the upgrade path below leads there. For this
project it would add an ALB, several task definitions, service discovery, NAT or VPC
endpoints, and managed-DB costs, which is roughly 5× the moving parts and cost of what is
needed to demonstrate the concepts. The containers, the images in ECR, IAM roles, S3 and
CloudWatch are the same in both designs, so moving later is incremental.

### Upgrade path (documented, not built)

1. Move Postgres to **RDS** (backups, Multi-AZ) and change only `DATABASE_URL`.
2. Move Redis to **ElastiCache** and change only `REDIS_URL`.
3. Move API and worker to **ECS Fargate** services behind an **ALB**, using the same images and task roles in place of the instance role.

## 3. ECR

- Two repositories: `ai-data-analyst-backend` and `ai-data-analyst-frontend`. The worker uses the backend image with a different command.
- Image tag immutability is enabled. Tags are `sha-<git sha>`, plus `vX.Y.Z` on releases.
- Scan on push is enabled. A lifecycle policy keeps the last N untagged images.

## 4. CI/CD authentication

GitHub Actions authenticates with **OIDC** (`aws-actions/configure-aws-credentials` with
`role-to-assume`). The IAM role trust policy is restricted to this repository and the `main`
branch. No AWS access keys are stored in GitHub secrets.

## 5. What the owner must configure (Phase 12, with approval)

This list will be finalised in Phase 12. Expected items:

- AWS account and region choice, plus a budget alarm
- Terraform remote state bucket (S3 with native lockfile locking)
- A domain/DNS name for TLS, if HTTPS with a real certificate is wanted
- GitHub repository variables: AWS role ARN, region, ECR repository names
- SSM parameters for the secrets
