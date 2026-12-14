variable "location" {
  type = string
}

resource "terraform_data" "allocation_metadata" {
  input = { location = var.location }
}

output "location" {
  value = terraform_data.allocation_metadata.output.location
}
