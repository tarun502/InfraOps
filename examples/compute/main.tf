terraform {
  required_version = ">= 1.6.0"
}

module "allocation" {
  source   = "./modules/allocation"
  location = var.location
}

variable "location" {
  type    = string
  default = "uksouth"
}

output "location" {
  value = module.allocation.location
}
